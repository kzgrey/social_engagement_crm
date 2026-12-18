from __future__ import annotations

from collections import deque
import ctypes
from dataclasses import dataclass
import re
import sys
import time
from typing import Any, Iterator, Optional, Protocol
from urllib.parse import urlsplit

from kass_collector_automation.mouse import ScreenRect
from kass_contracts import canonicalize_linkedin_thread_id


_ACTIVE_MARKER = ". Active conversation"
_DETAILS_MARKER = ". Press return to go to conversation details"

_CAPTCHA_FRAME_RE = re.compile(
    r"(?:recaptcha|hcaptcha|arkose|funcaptcha|turnstile|challenges\.cloudflare\.com"
    r"|captcha|checkpoint/challenge|security verification)",
    re.IGNORECASE,
)
_CAPTCHA_PHRASE_RE = re.compile(
    r"(?:i(?:'m| am) not a robot|recaptcha challenge|select all (?:squares|images) with"
    r"|verify you are human|let'?s do a quick security check|complete the security check"
    r"|press\s*&\s*hold|security verification|funcaptcha|hcaptcha|arkose)",
    re.IGNORECASE,
)


_FILTER_ALIASES: tuple[tuple[str, str, bool], ...] = (
    ("filter messages", "filter_menu", True),
    ("more filters", "filter_menu", True),
    ("inbox filter", "filter_menu", True),
    ("filters", "filter_menu", True),
    ("filter", "filter_menu", True),
    ("focused inbox", "focused", False),
    ("focused", "focused", False),
    ("other inbox", "other", False),
    ("other", "other", False),
    ("unread", "unread", False),
    ("my connections", "my connections", False),
    ("connections", "my connections", False),
    ("inmail", "inmail", False),
    ("starred", "starred", False),
    ("archived", "archived", False),
    ("archive", "archived", False),
    ("spam", "spam", False),
    ("jobs", "jobs", False),
    ("all messages", "all", False),
    ("all", "all", False),
)

_INBOX_MODE_KEYS = frozenset({"focused", "other", "archived", "spam"})
_FILTER_CONTROL_TYPES = frozenset(
    {
        "ButtonControl",
        "TabItemControl",
        "RadioButtonControl",
        "CheckBoxControl",
        "MenuItemControl",
        "ComboBoxControl",
    }
)
_MENU_ITEM_CONTROL_TYPES = frozenset(
    {
        "MenuItemControl",
        "ListItemControl",
        "ButtonControl",
        "RadioButtonControl",
        "CheckBoxControl",
        "TabItemControl",
    }
)
_THREAD_URL_RE = re.compile(r"/messaging/thread/([^/?#]+)", re.IGNORECASE)
_NOTIF_FILTER_ALIASES: tuple[tuple[str, str], ...] = (
    ("all", "all"),
    ("jobs", "jobs"),
    ("my posts", "my posts"),
    ("mentions", "mentions"),
    ("comments", "comments"),
    ("reactions", "reactions"),
)
_POST_EXPAND_RE = re.compile(
    r"^(?:[\u2026.]+\s*(?:see\s+)?more(?:\s*,.*)?|"
    r"(?:see|read|show)\s+more(?:\s+(?:text|of\s+this\s+post|description|comment)|,.*)?)$",
    re.IGNORECASE,
)
_POST_EXPAND_EXCLUDE_RE = re.compile(
    r"\b(?:messaging\s+options|notifications?|jobs?|details?|suggestions?)\b",
    re.IGNORECASE,
)
_NOTIF_BOILERPLATE_RE = re.compile(
    r"^(?:manage your notifications|view settings|notifications settings|"
    r"improve your notifications|primary navigation|global navigation|"
    r"try premium|unlock |\s*all\s*|\s*my posts\s*|\s*mentions\s*)$",
    re.IGNORECASE,
)
_NOTIF_TIME_RE = re.compile(
    r"\b(?:\d+\s*(?:s|sec|secs|second|seconds|m|min|mins|minute|minutes|"
    r"h|hr|hrs|hour|hours|d|day|days|w|wk|wks|week|weeks|mo|mos|month|months|yr|yrs|year|years)"
    r"|now|just now|today|yesterday)\b",
    re.IGNORECASE,
)
_NOTIF_ACTION_BUTTON_RE = re.compile(
    r"^(?:more|options|settings|dismiss|delete|mute|turn off|mark as|"
    r"like|react|comment|repost|send|open the options|notification settings)\b",
    re.IGNORECASE,
)


def extract_thread_id_from_url(url: Optional[str]) -> Optional[str]:
    """Extract and canonicalize a LinkedIn conversation thread ID from Chrome's URL."""
    raw = (url or "").strip()
    if not raw:
        return None
    m = _THREAD_URL_RE.search(raw)
    if not m:
        return None
    return canonicalize_linkedin_thread_id(m.group(1)) or m.group(1)


def match_filter_label(raw_name: str) -> tuple[Optional[str], bool]:
    """Map an accessible control Name to (canonical_filter_key, is_menu_trigger)."""
    cleaned = " ".join((raw_name or "").split()).strip().lower()
    if not cleaned:
        return None, False
    # Strip trailing badges/counts or accessibility suffix words (e.g. "Unread (4)", "Focused tab, selected")
    cleaned = re.sub(r"[,\.]\s*(?:selected|pressed|checked|active|tab)\b.*$", "", cleaned).strip()
    cleaned = re.sub(r"\s*\(\d+\)\s*$", "", cleaned).strip()
    cleaned = re.sub(r"\s+\d+\s*$", "", cleaned).strip()
    cleaned = re.sub(r"\s+(?:filter|messages|conversations)$", "", cleaned).strip()
    for phrase, key, is_menu in _FILTER_ALIASES:
        if cleaned == phrase:
            return key, is_menu
    return None, False


def _split_linkedin_url(url: str) -> Optional[tuple[str, str, str]]:
    raw = (url or "").strip()
    if not raw:
        return None
    if "://" not in raw:
        raw = f"https://{raw}"
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return None
    host = (parsed.hostname or "").lower()
    if host != "linkedin.com" and not host.endswith(".linkedin.com"):
        return None
    path = parsed.path or "/"
    return host, path, parsed.query or ""


def is_linkedin_url(url: str) -> bool:
    """Return True when the URL belongs to linkedin.com."""
    return _split_linkedin_url(url) is not None


def is_linkedin_messaging_url(url: str) -> bool:
    """Return True when the URL is on linkedin.com under the /messaging path."""
    parts = _split_linkedin_url(url)
    if parts is None:
        return False
    _, path, _ = parts
    return path == "/messaging" or path.startswith("/messaging/")


def is_linkedin_notifications_url(url: str) -> bool:
    """Return True when the URL is on linkedin.com under /notifications."""
    parts = _split_linkedin_url(url)
    if parts is None:
        return False
    _, path, _ = parts
    return path == "/notifications" or path.startswith("/notifications/")


def classify_linkedin_page(url: Optional[str]) -> str:
    """Classify the active LinkedIn URL into notifications, post, messaging, or other."""
    parts = _split_linkedin_url(url or "")
    if parts is None:
        return "other"
    path = parts[1].lower()
    query = parts[2].lower()
    if path == "/notifications" or path.startswith("/notifications/"):
        return "notifications"
    if path == "/messaging" or path.startswith("/messaging/"):
        return "messaging"
    if (
        path.startswith("/feed/update/")
        or path.startswith("/posts/")
        or path.startswith("/pulse/")
        or "/recent-activity/" in path
        or "urn:li:activity:" in path
        or "urn:li:ugcpost:" in path
        or "urn:li:share:" in path
        or "highlightedupdateurn=" in query
    ):
        return "post"
    return "other"


def match_notification_filter_label(raw_name: str) -> Optional[str]:
    """Map an accessible control Name on /notifications/ to a canonical filter key."""
    cleaned = " ".join((raw_name or "").split()).strip().lower()
    if not cleaned:
        return None
    cleaned = re.sub(r"[,\.]\s*(?:selected|pressed|checked|active|tab)\b.*$", "", cleaned).strip()
    cleaned = re.sub(r"\s*\(\d+\)\s*$", "", cleaned).strip()
    cleaned = re.sub(r"\s+filter$", "", cleaned).strip()
    for phrase, key in _NOTIF_FILTER_ALIASES:
        if cleaned == phrase:
            return key
    return None


@dataclass(frozen=True)
class ConversationRow:
    index: int
    title: str
    is_active: bool
    rect: ScreenRect
    raw_name: str


@dataclass(frozen=True)
class FilterControl:
    name: str
    canonical_key: str
    rect: ScreenRect
    is_selected: bool = False
    is_menu_trigger: bool = False
    is_expanded: bool = False


@dataclass(frozen=True)
class MessagingSnapshot:
    window_title: str
    rows: tuple[ConversationRow, ...]
    active_index: Optional[int]
    list_rect: Optional[ScreenRect]
    page_url: Optional[str] = None
    safety_stop_reason: Optional[str] = None
    safety_stop_detail: Optional[str] = None
    filters: tuple[FilterControl, ...] = ()
    filter_menu_button: Optional[FilterControl] = None


@dataclass(frozen=True)
class NotificationItem:
    index: int
    title: str
    rect: ScreenRect
    target_rect: ScreenRect
    is_unread: bool
    raw_name: str
    is_mention_hint: bool = False


@dataclass(frozen=True)
class NotificationSnapshot:
    window_title: str
    items: tuple[NotificationItem, ...]
    list_rect: Optional[ScreenRect]
    page_url: Optional[str] = None
    page_kind: str = "other"
    safety_stop_reason: Optional[str] = None
    safety_stop_detail: Optional[str] = None
    filters: tuple[FilterControl, ...] = ()


@dataclass(frozen=True)
class ExpandButton:
    name: str
    rect: ScreenRect


@dataclass(frozen=True)
class PostExpansionSnapshot:
    window_title: str
    expand_buttons: tuple[ExpandButton, ...]
    page_url: Optional[str] = None
    page_kind: str = "other"
    content_rect: Optional[ScreenRect] = None
    safety_stop_reason: Optional[str] = None
    safety_stop_detail: Optional[str] = None


class MessagingUIBackend(Protocol):
    def focus_chrome_window(self) -> str: ...

    def inspect_messaging(self) -> MessagingSnapshot: ...


def _safe_rect(ctrl: Any) -> Optional[ScreenRect]:
    try:
        rect_obj = ctrl.BoundingRectangle
    except Exception:
        return None
    if rect_obj is None:
        return None
    return ScreenRect(
        left=int(rect_obj.left),
        top=int(rect_obj.top),
        right=int(rect_obj.right),
        bottom=int(rect_obj.bottom),
    )


def _safe_value(ctrl: Any) -> str:
    if hasattr(ctrl, "GetValuePattern"):
        try:
            vp = ctrl.GetValuePattern()
            if vp is not None:
                val = str(getattr(vp, "Value", "") or "").strip()
                if val:
                    return val
        except Exception:
            pass
    if hasattr(ctrl, "GetLegacyIAccessiblePattern"):
        try:
            lp = ctrl.GetLegacyIAccessiblePattern()
            if lp is not None:
                val = str(getattr(lp, "Value", "") or "").strip()
                if val:
                    return val
        except Exception:
            pass
    return ""


def _safe_control_type(ctrl: Any) -> Optional[str]:
    try:
        ctype = getattr(ctrl, "ControlTypeName", None)
        return str(ctype) if ctype else None
    except Exception:
        return None


def _safe_attr(ctrl: Any, attr_name: str, default: str = "") -> str:
    try:
        val = getattr(ctrl, attr_name, default)
        return str(val) if val is not None else default
    except Exception:
        return default


def _safe_children(ctrl: Any) -> Any:
    try:
        return ctrl.GetChildren() or ()
    except Exception:
        return ()


def _safe_name(ctrl: Any) -> str:
    try:
        return str(ctrl.Name or "").strip()
    except Exception:
        return ""


def _safe_is_offscreen(ctrl: Any) -> bool:
    try:
        return bool(getattr(ctrl, "IsOffscreen", False))
    except Exception:
        return False


def _has_selection_pattern(ctrl: Any) -> bool:
    if hasattr(ctrl, "GetSelectionItemPattern"):
        try:
            return ctrl.GetSelectionItemPattern() is not None
        except Exception:
            return False
    return False


def _intersect_rects(a: Optional[ScreenRect], b: Optional[ScreenRect]) -> Optional[ScreenRect]:
    if a is None or a.width <= 0 or a.height <= 0:
        return b
    if b is None or b.width <= 0 or b.height <= 0:
        return a
    left = max(a.left, b.left)
    top = max(a.top, b.top)
    right = min(a.right, b.right)
    bottom = min(a.bottom, b.bottom)
    if right <= left or bottom <= top:
        return a
    return ScreenRect(left=left, top=top, right=right, bottom=bottom)


def _safe_is_selected(ctrl: Any, raw_name: str) -> bool:
    if hasattr(ctrl, "GetSelectionItemPattern"):
        try:
            sp = ctrl.GetSelectionItemPattern()
            if sp is not None and bool(getattr(sp, "IsSelected", False)):
                return True
        except Exception:
            pass
    if hasattr(ctrl, "GetTogglePattern"):
        try:
            tp = ctrl.GetTogglePattern()
            if tp is not None and int(getattr(tp, "ToggleState", 0)) == 1:
                return True
        except Exception:
            pass
    aria = _safe_attr(ctrl, "AriaProperties").lower()
    if any(tok in aria for tok in ("selected=true", "pressed=true", "checked=true")):
        return True
    lowered = (raw_name or "").lower()
    return any(tok in lowered for tok in (", selected", ", pressed", ", checked"))


def _collect_control_text(ctrl: Any, *, max_nodes: int = 120) -> str:
    """Collect accessible Name text across a container control and its descendants."""
    parts: list[str] = []
    root_name = _safe_name(ctrl)
    if root_name:
        parts.append(root_name)

    for child in _iter_controls(ctrl, max_nodes=max_nodes):
        child_name = _safe_name(child)
        if child_name and (not parts or parts[-1] != child_name):
            parts.append(child_name)
    return " ".join(parts).strip()


def _is_filter_bar_text(text: str) -> bool:
    """Return True when text consists solely of notification filter labels (e.g. 'My posts All Jobs Mentions')."""
    remainder = " ".join((text or "").lower().split()).strip()
    if not remainder:
        return False
    for phrase, _key in sorted(_NOTIF_FILTER_ALIASES, key=lambda pair: -len(pair[0])):
        remainder = re.sub(rf"\b{re.escape(phrase)}\b", " ", remainder)
    remainder = re.sub(r"[\s,•·|()0-9]+", "", remainder)
    return remainder == ""


def _has_filter_children(ctrl: Any) -> bool:
    check_hits = 0
    for desc in _iter_controls(ctrl, max_depth=3, max_nodes=25):
        if _safe_control_type(desc) in {"CheckBoxControl", "TabItemControl", "RadioButtonControl"}:
            if match_notification_filter_label(_safe_name(desc)) is not None:
                check_hits += 1
                if check_hits >= 2:
                    return True
    return False


def clean_conversation_row_title(raw_name: str) -> str:
    text = " ".join((raw_name or "").split()).strip()
    text = re.sub(r"\.\s*Active conversation\b", "", text, flags=re.IGNORECASE)
    text = re.sub(
        r"\.\s*Press return to go to conversation details\b",
        "",
        text,
        flags=re.IGNORECASE,
    )
    return text.strip(" .")


def _iter_controls(
    root: Any,
    *,
    max_depth: Optional[int] = None,
    max_nodes: Optional[int] = None,
) -> Iterator[Any]:
    """Breadth-first traversal of a UIA control tree using GetChildren()."""
    queue: deque[tuple[Any, int]] = deque()
    try:
        initial_children = root.GetChildren() or ()
    except Exception:
        initial_children = ()
    for child in initial_children:
        queue.append((child, 1))

    visited = 0
    while queue:
        ctrl, depth = queue.popleft()
        visited += 1
        if max_nodes is not None and visited > max_nodes:
            break
        yield ctrl
        if max_depth is not None and depth >= max_depth:
            continue
        try:
            children = ctrl.GetChildren() or ()
        except Exception:
            children = ()
        for child in children:
            queue.append((child, depth + 1))


_LEADING_ELLIPSIS_MORE_RE = re.compile(
    r"^[\u2026.\s]+(?:see\s+)?more\b",
    re.IGNORECASE,
)


def _refine_expand_rect_to_more(
    rect: ScreenRect,
    *,
    name: str,
    viewport: Optional[ScreenRect],
    non_expand_links: list[ScreenRect],
    prefer_exact_rect: bool = False,
) -> Optional[ScreenRect]:
    """Narrow an inline expand rect so OS clicks land strictly on 'more', clear of preceding links."""
    left = rect.left
    top = rect.top
    right = rect.right
    bottom = rect.bottom
    if viewport is not None:
        left = max(left, viewport.left + 2)
        right = min(right, viewport.right - 2)
    width = right - left
    height = bottom - top
    if width < 14 or height < 10:
        return None

    # For controls like '… more' or '...more', skip the leading ellipsis so we click on 'more'.
    if not prefer_exact_rect and _LEADING_ELLIPSIS_MORE_RE.match(name) and width >= 38:
        shift = min(max(8, int(width * 0.40)), max(8, width - 26))
        left = min(right - 24, left + shift)

    # Never overlap the right edge of an immediately preceding HyperlinkControl on the same line.
    for lr in non_expand_links:
        if lr.bottom <= top + 2 or lr.top >= bottom - 2:
            continue
        if lr.left < right and lr.right >= left - 2 and lr.right <= right - 18:
            left = max(left, lr.right + 4)

    if right - left < 14:
        return None
    return ScreenRect(left=left, top=top, right=right, bottom=bottom)


def _find_inner_more_text_rect(ctrl: Any, *, viewport: Optional[ScreenRect]) -> Optional[ScreenRect]:
    """Return the exact bounding rect of an inner 'more' TextControl inside a compound button."""
    for child in _iter_controls(ctrl, max_nodes=12):
        if child is ctrl:
            continue
        if _safe_control_type(child) != "TextControl" or _safe_is_offscreen(child):
            continue
        cname = " ".join(_safe_name(child).split()).strip().lower()
        if cname not in {"more", "see more"}:
            continue
        crect = _safe_rect(child)
        if crect is None or crect.width < 14 or crect.height < 10:
            continue
        if viewport is not None:
            left = max(crect.left, viewport.left + 2)
            right = min(crect.right, viewport.right - 2)
            top = max(crect.top, viewport.top + 2)
            bottom = min(crect.bottom, viewport.bottom - 2)
            if right - left >= 14 and bottom - top >= 10:
                return ScreenRect(left=left, top=top, right=right, bottom=bottom)
        else:
            return crect
    return None


class WindowsChromeMessagingUIA:
    """Reads live Google Chrome LinkedIn Messaging layout using Windows UI Automation."""

    def __init__(
        self,
        *,
        window_title_hint: str = "LinkedIn",
        max_walk_nodes: int = 6000,
        _auto: Any = None,
    ) -> None:
        if _auto is not None:
            self._auto = _auto
        else:
            if sys.platform != "win32":
                raise RuntimeError("WindowsChromeMessagingUIA is only supported on Windows.")
            try:
                import uiautomation as auto  # type: ignore[import-not-found]
            except ImportError as exc:
                raise RuntimeError(
                    "Missing 'uiautomation' package. Install with: pip install uiautomation"
                ) from exc
            self._auto = auto
        self.window_title_hint = window_title_hint.lower()
        self.max_walk_nodes = max_walk_nodes
        if _auto is None and sys.platform == "win32":
            try:
                ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))  # type: ignore[attr-defined]
            except Exception:
                try:
                    ctypes.windll.user32.SetProcessDPIAware()  # type: ignore[attr-defined]
                except Exception:
                    pass

    def _find_chrome_window(self):
        root = self._auto.GetRootControl()
        fallback = None
        for win in _safe_children(root):
            if _safe_attr(win, "ClassName") != "Chrome_WidgetWin_1":
                continue
            title = _safe_name(win)
            if not title or "devtools" in title.lower():
                continue
            if "chrome" not in title.lower():
                continue
            if self.window_title_hint in title.lower() or "messaging" in title.lower():
                return win
            if fallback is None:
                fallback = win
        if fallback is not None:
            return fallback
        raise RuntimeError(
            "Could not find a running Google Chrome window. Open Google Chrome to LinkedIn Messaging."
        )

    def focus_chrome_window(self) -> str:
        win = self._find_chrome_window()
        try:
            win.SetActive()
        except Exception:
            try:
                win.SetFocus()
            except Exception:
                pass
        return _safe_name(win) or "Google Chrome"

    def _find_document_root(self, win: Any) -> Any:
        # Chrome enables its renderer accessibility tree lazily on first UIA query.
        # Probe briefly and allow up to ~1.5s if no DocumentControl appears immediately.
        for attempt in range(4):
            docs: list[Any] = []
            for ctrl in _iter_controls(win, max_depth=8, max_nodes=1500):
                if _safe_control_type(ctrl) == "DocumentControl":
                    docs.append(ctrl)
            if docs:
                for doc in docs:
                    doc_name = _safe_name(doc).lower()
                    if self.window_title_hint in doc_name or "messaging" in doc_name:
                        return doc
                # Pick the largest visible DocumentControl if none explicitly matched title
                docs.sort(
                    key=lambda d: (
                        (_safe_rect(d).width * _safe_rect(d).height)
                        if _safe_rect(d) is not None
                        else 0
                    ),
                    reverse=True,
                )
                return docs[0]
            if attempt < 3:
                time.sleep(0.4)
        return None

    def _find_conversation_list(self, search_root: Any) -> Any:
        if hasattr(search_root, "ListControl"):
            try:
                candidate = search_root.ListControl(searchDepth=25, Name="Conversation List")
                if hasattr(candidate, "Exists") and candidate.Exists(
                    maxSearchSeconds=1.2, searchIntervalSeconds=0.2
                ):
                    return candidate
            except Exception:
                pass

        for ctrl in _iter_controls(search_root, max_nodes=self.max_walk_nodes):
            if _safe_control_type(ctrl) != "ListControl":
                continue
            if "conversation list" in _safe_name(ctrl).lower():
                return ctrl
        return None

    def _discover_filters(
        self,
        search_root: Any,
        *,
        list_rect: Optional[ScreenRect],
        viewport: Optional[ScreenRect],
    ) -> tuple[list[FilterControl], Optional[FilterControl]]:
        filters: list[FilterControl] = []
        seen_keys: set[str] = set()
        menu_btn: Optional[FilterControl] = None

        for ctrl in _iter_controls(search_root, max_nodes=self.max_walk_nodes):
            ctype = _safe_control_type(ctrl)
            if ctype not in _FILTER_CONTROL_TYPES:
                continue
            raw_name = _safe_name(ctrl)
            key, is_menu = match_filter_label(raw_name)
            if key is None:
                continue

            raw_rect = _safe_rect(ctrl)
            if raw_rect is None or raw_rect.width < 20 or raw_rect.height < 16:
                continue
            clipped = self._clip_filter_rect(ctrl, raw_rect, viewport)
            if clipped is None:
                continue

            # Keep within the messaging filter bar (above Conversation List, below Global Navigation)
            if list_rect is not None:
                if clipped.top >= list_rect.top - 2:
                    continue
                if clipped.top < list_rect.top - 170:
                    continue
                if clipped.left > max(list_rect.right + 650, list_rect.left + 1200):
                    continue

            aria = _safe_attr(ctrl, "AriaProperties").lower()
            is_expanded = "expanded=true" in aria
            has_pressed = "pressed=" in aria
            is_inbox_dropdown = (
                not is_menu
                and key in _INBOX_MODE_KEYS
                and ctype in {"ButtonControl", "ComboBoxControl"}
                and not has_pressed
                and not _has_selection_pattern(ctrl)
            )
            selected = True if is_inbox_dropdown else _safe_is_selected(ctrl, raw_name)
            fc = FilterControl(
                name=raw_name,
                canonical_key=key,
                rect=clipped,
                is_selected=selected,
                is_menu_trigger=is_menu or is_inbox_dropdown,
                is_expanded=is_expanded,
            )
            if is_menu:
                if menu_btn is None:
                    menu_btn = fc
            else:
                if key not in seen_keys:
                    seen_keys.add(key)
                    filters.append(fc)
                if is_inbox_dropdown and menu_btn is None:
                    menu_btn = fc

        filters.sort(key=lambda f: (f.rect.top, f.rect.left))
        return filters, menu_btn

    def _clip_filter_rect(
        self, ctrl: Any, rect: ScreenRect, viewport: Optional[ScreenRect]
    ) -> Optional[ScreenRect]:
        if viewport is not None and viewport.width > 0 and viewport.height > 0:
            left = max(rect.left, viewport.left)
            top = max(rect.top, viewport.top)
            right = min(rect.right, viewport.right)
            bottom = min(rect.bottom, viewport.bottom)
            if right - left < 20 or bottom - top < 16:
                return None
            return ScreenRect(left=left, top=top, right=right, bottom=bottom)
        if _safe_is_offscreen(ctrl):
            return None
        return rect

    def _find_open_filter_popup(self, search_root: Any) -> Any:
        """Locate an open inbox-filter dropdown container (e.g. 'Focused Other Archived Spam')."""
        for ctrl in _iter_controls(search_root, max_nodes=self.max_walk_nodes):
            ctype = _safe_control_type(ctrl)
            if ctype not in {"GroupControl", "MenuControl", "ListControl", "PaneControl"}:
                continue
            words = [tok for tok in _safe_name(ctrl).lower().split() if tok]
            if len(words) < 2:
                continue
            matched_keys = {match_filter_label(w)[0] for w in words}
            matched_keys.discard(None)
            matched_keys.discard("filter_menu")
            if len(matched_keys) >= 2:
                rect = _safe_rect(ctrl)
                if rect is not None and rect.width >= 40 and rect.height >= 40 and not _safe_is_offscreen(ctrl):
                    return ctrl
        return None

    def inspect_filter_menu_items(self) -> tuple[FilterControl, ...]:
        """Inspect currently visible popup/dropdown filter items after clicking a filter menu button."""
        win = self._find_chrome_window()
        doc_root = self._find_document_root(win)
        root = doc_root or win
        viewport = _safe_rect(doc_root) if doc_root is not None else _safe_rect(win)
        popup = self._find_open_filter_popup(root)
        scan_root = popup or root
        items: list[FilterControl] = []
        seen_keys: set[str] = set()

        for ctrl in _iter_controls(scan_root, max_nodes=self.max_walk_nodes):
            ctype = _safe_control_type(ctrl)
            if ctype not in _MENU_ITEM_CONTROL_TYPES:
                continue
            raw_name = _safe_name(ctrl)
            key, is_menu = match_filter_label(raw_name)
            if key is None or is_menu:
                continue
            if popup is None and "expanded=true" in _safe_attr(ctrl, "AriaProperties").lower():
                continue
            raw_rect = _safe_rect(ctrl)
            if raw_rect is None:
                continue
            clipped = self._clip_filter_rect(ctrl, raw_rect, viewport)
            if clipped is None or clipped.height > 80:
                continue
            if key in seen_keys:
                continue
            seen_keys.add(key)
            items.append(
                FilterControl(
                    name=raw_name,
                    canonical_key=key,
                    rect=clipped,
                    is_selected=_safe_is_selected(ctrl, raw_name),
                    is_menu_trigger=False,
                )
            )
        items.sort(key=lambda f: (f.rect.top, f.rect.left))
        return tuple(items)

    def _clip_to_viewport(
        self, ctrl: Any, rect: ScreenRect, viewport: Optional[ScreenRect]
    ) -> Optional[ScreenRect]:
        if viewport is not None and viewport.width > 0 and viewport.height > 0:
            left = max(rect.left, viewport.left)
            top = max(rect.top, viewport.top)
            right = min(rect.right, viewport.right)
            bottom = min(rect.bottom, viewport.bottom)
            # Require enough visible height so pick_safe_target_point never clicks clipped edges/taskbar
            if right - left < 80 or bottom - top < 44:
                return None
            return ScreenRect(left=left, top=top, right=right, bottom=bottom)
        if _safe_is_offscreen(ctrl):
            return None
        return rect

    def _effective_row_rect(self, ctrl: Any) -> Optional[ScreenRect]:
        rect = _safe_rect(ctrl)
        if rect is not None and rect.width >= 80 and rect.height >= 30:
            return rect
        for desc in _iter_controls(ctrl, max_depth=3, max_nodes=25):
            d_rect = _safe_rect(desc)
            if d_rect is not None and d_rect.width >= 80 and d_rect.height >= 30:
                return d_rect
        return None

    def _rows_from_list_control(
        self, list_ctrl: Any, *, viewport: Optional[ScreenRect] = None
    ) -> list[ConversationRow]:
        rows: list[ConversationRow] = []
        seen_rects: set[tuple[int, int, int, int]] = set()
        children = _safe_children(list_ctrl)

        for child in children:
            raw_rect = self._effective_row_rect(child)
            if raw_rect is None:
                continue
            rect = self._clip_to_viewport(child, raw_rect, viewport)
            if rect is None:
                continue

            rect_key = (rect.left, rect.top, rect.right, rect.bottom)
            if rect_key in seen_rects:
                continue

            combined_text = _collect_control_text(child, max_nodes=120)
            if not combined_text:
                continue

            seen_rects.add(rect_key)
            is_active = _ACTIVE_MARKER.lower() in combined_text.lower()
            rows.append(
                ConversationRow(
                    index=len(rows),
                    title=clean_conversation_row_title(combined_text),
                    is_active=is_active,
                    rect=rect,
                    raw_name=combined_text,
                )
            )
        return rows

    def _rows_via_marker_fallback(
        self, search_root: Any, *, viewport: Optional[ScreenRect] = None
    ) -> list[ConversationRow]:
        rows: list[ConversationRow] = []
        seen_rects: set[tuple[int, int, int, int]] = set()

        for ctrl in _iter_controls(search_root, max_nodes=self.max_walk_nodes):
            name = _safe_name(ctrl)
            if not name or _DETAILS_MARKER.lower() not in name.lower():
                continue

            # Walk upward from visually-hidden 1x1px text leaf to find clickable row container
            row_ctrl = ctrl
            row_rect = _safe_rect(row_ctrl)
            if row_rect is None or row_rect.width < 80 or row_rect.height < 30:
                ancestor = ctrl
                for _ in range(6):
                    try:
                        ancestor = ancestor.GetParentControl()
                    except Exception:
                        ancestor = None
                    if ancestor is None:
                        break
                    a_rect = _safe_rect(ancestor)
                    if (
                        a_rect is not None
                        and a_rect.width >= 150
                        and 35 <= a_rect.height <= 260
                    ):
                        row_ctrl = ancestor
                        row_rect = a_rect
                        if _safe_control_type(ancestor) == "ListItemControl":
                            break

            if row_rect is None or row_rect.width < 80 or row_rect.height < 30:
                continue
            clipped_rect = self._clip_to_viewport(row_ctrl, row_rect, viewport)
            if clipped_rect is None:
                continue
            row_rect = clipped_rect

            rect_key = (row_rect.left, row_rect.top, row_rect.right, row_rect.bottom)
            if rect_key in seen_rects:
                continue
            seen_rects.add(rect_key)

            combined_text = _collect_control_text(row_ctrl, max_nodes=120) or name
            is_active = _ACTIVE_MARKER.lower() in combined_text.lower()
            rows.append(
                ConversationRow(
                    index=len(rows),
                    title=clean_conversation_row_title(combined_text),
                    is_active=is_active,
                    rect=row_rect,
                    raw_name=combined_text,
                )
            )
        return rows

    def inspect_diagnostics(self) -> list[str]:
        """Collect lightweight UIA tree diagnostics when row discovery returns 0 rows."""
        lines: list[str] = []
        win = self._find_chrome_window()
        lines.append(f"Matched Chrome window: {_safe_name(win)} ({_safe_rect(win)})")
        docs = [
            f"{_safe_name(c) or '<unnamed>'} ({_safe_rect(c)})"
            for c in _iter_controls(win, max_depth=8, max_nodes=1500)
            if _safe_control_type(c) == "DocumentControl"
        ]
        lines.append(f"DocumentControls found (depth<=8): {len(docs)} -> {docs[:5]}")
        search_root = self._find_document_root(win) or win
        lists = []
        conv_list = None
        for c in _iter_controls(search_root, max_nodes=min(self.max_walk_nodes, 3000)):
            if _safe_control_type(c) == "ListControl":
                cname = _safe_name(c)
                n_children = len(_safe_children(c))
                lists.append(f"{cname or '<unnamed>'} (children={n_children})")
                if conv_list is None and "conversation list" in cname.lower():
                    conv_list = c
        lines.append(f"ListControls sampled: {lists[:8]}")
        if conv_list is not None:
            children = list(_safe_children(conv_list))[:5]
            for idx, ch in enumerate(children):
                lines.append(
                    f"  Conversation List child[{idx}]: type={_safe_control_type(ch) or '?'} "
                    f"rect={_safe_rect(ch)} offscreen={_safe_is_offscreen(ch)} "
                    f"name={_safe_name(ch)[:50]!r} text={_collect_control_text(ch, max_nodes=40)[:90]!r}"
                )
        return lines

    def inspect_filter_diagnostics(self) -> list[str]:
        """List accessible controls near/above Conversation List when filter discovery is incomplete."""
        win = self._find_chrome_window()
        doc_root = self._find_document_root(win)
        search_root = doc_root or win
        viewport = _safe_rect(doc_root) if doc_root is not None else _safe_rect(win)
        conv_list = self._find_conversation_list(search_root)
        list_rect = _safe_rect(conv_list) if conv_list is not None else None
        out: list[str] = [
            f"viewport={viewport} list_rect={list_rect}",
        ]
        for ctrl in _iter_controls(search_root, max_nodes=min(self.max_walk_nodes, 4500)):
            ctype = _safe_control_type(ctrl)
            name = _safe_name(ctrl)
            if not name and ctype not in _FILTER_CONTROL_TYPES:
                continue
            rect = _safe_rect(ctrl)
            if rect is None or rect.width < 12 or rect.height < 12:
                continue
            if list_rect is not None and (rect.top >= list_rect.top + 10 or rect.top < list_rect.top - 320):
                continue
            if viewport is not None and (rect.bottom <= viewport.top or rect.top >= viewport.bottom):
                continue
            aria = _safe_attr(ctrl, "AriaProperties")
            aria_note = f" aria={aria!r}" if aria else ""
            out.append(
                f"{ctype}: {name!r}{aria_note} rect=({rect.left},{rect.top}..{rect.right},{rect.bottom})"
            )
            if len(out) >= 60:
                break
        return out

    def _extract_chrome_url(self, win: Any) -> Optional[str]:
        """Read Chrome's Omnibox URL from toolbar UIA without descending into DocumentControls."""
        queue: deque[tuple[Any, int]] = deque()
        try:
            for ch in win.GetChildren() or ():
                queue.append((ch, 1))
        except Exception:
            return None

        visited = 0
        fallback_candidate: Optional[str] = None
        while queue and visited < 500:
            ctrl, depth = queue.popleft()
            visited += 1
            ctype = _safe_control_type(ctrl)
            if ctype == "DocumentControl":
                continue

            if ctype == "EditControl":
                cname = _safe_name(ctrl).lower()
                aid = _safe_attr(ctrl, "AutomationId").lower()
                val = _safe_value(ctrl)
                if val and ("address" in cname or "omnibox" in aid or "url" in cname):
                    return val
                if val and ("linkedin.com/" in val.lower() or "://" in val) and " " not in val:
                    fallback_candidate = fallback_candidate or val

            if depth < 8:
                try:
                    for ch in ctrl.GetChildren() or ():
                        queue.append((ch, depth + 1))
                except Exception:
                    pass
        return fallback_candidate

    def _detect_visible_captcha(
        self, win: Any, doc_root: Any, viewport: Optional[ScreenRect]
    ) -> Optional[str]:
        """Detect a visible CAPTCHA/challenge iframe without tripping on hidden 0x0 reCAPTCHA."""
        docs: list[Any] = []
        for ctrl in _iter_controls(win, max_depth=18, max_nodes=2500):
            if _safe_control_type(ctrl) == "DocumentControl":
                docs.append(ctrl)

        for dctrl in docs:
            dname = _safe_name(dctrl)
            dval = _safe_value(dctrl)
            meta = f"{dname} {dval}".strip()

            if dctrl is doc_root:
                if meta and _CAPTCHA_FRAME_RE.search(meta):
                    return f"Security/CAPTCHA frame title or URL matched: {meta[:100]}"
                continue

            rect = _safe_rect(dctrl)
            if rect is None:
                continue
            clipped = self._clip_to_viewport(dctrl, rect, viewport)
            if clipped is None or clipped.width < 120 or clipped.height < 120:
                continue

            if meta and _CAPTCHA_FRAME_RE.search(meta):
                return (
                    f"Visible CAPTCHA iframe ({clipped.width}x{clipped.height}px): "
                    f"{meta[:100]}"
                )

            # Avoid scanning message text inside the LinkedIn Messaging interop-iframe itself
            has_conv_list = False
            desc_parts: list[str] = []
            for desc in _iter_controls(dctrl, max_nodes=80):
                if (
                    _safe_control_type(desc) == "ListControl"
                    and "conversation list" in _safe_name(desc).lower()
                ):
                    has_conv_list = True
                    break
                txt = _safe_name(desc)
                if txt:
                    desc_parts.append(txt)
            if has_conv_list:
                continue

            joined = " ".join(desc_parts)
            m = _CAPTCHA_PHRASE_RE.search(joined)
            if m:
                return (
                    f"Visible CAPTCHA challenge iframe ({clipped.width}x{clipped.height}px, "
                    f"matched '{m.group(0)}')"
                )
        return None

    def _inspect_page_safety(
        self,
        *,
        require_messaging_path: bool = False,
        require_linkedin_host: bool = True,
    ) -> tuple[
        Any,
        str,
        Any,
        Any,
        Optional[ScreenRect],
        Optional[str],
        Optional[str],
        Optional[str],
    ]:
        win = self._find_chrome_window()
        win_title = _safe_name(win) or "Google Chrome"
        doc_root = self._find_document_root(win)
        search_root = doc_root or win
        viewport = _safe_rect(doc_root) if doc_root is not None else _safe_rect(win)
        page_url = self._extract_chrome_url(win)

        safety_stop_reason: Optional[str] = None
        safety_stop_detail: Optional[str] = None

        if require_messaging_path:
            if page_url is not None:
                if not is_linkedin_messaging_url(page_url):
                    safety_stop_reason = "navigated_away_from_messaging"
                    safety_stop_detail = f"Browser navigated to '{page_url}' (outside /messaging/...)."
            else:
                doc_title = _safe_name(doc_root) if doc_root is not None else ""
                if "messaging" not in win_title.lower() and "messaging" not in doc_title.lower():
                    safety_stop_reason = "navigated_away_from_messaging"
                    safety_stop_detail = (
                        f"Active window/page title '{win_title}' is no longer LinkedIn Messaging."
                    )
        elif require_linkedin_host:
            if page_url is not None:
                if not is_linkedin_url(page_url):
                    safety_stop_reason = "navigated_away_from_linkedin"
                    safety_stop_detail = f"Browser navigated to '{page_url}' (outside linkedin.com)."
            else:
                doc_title = _safe_name(doc_root) if doc_root is not None else ""
                if "linkedin" not in win_title.lower() and "linkedin" not in doc_title.lower():
                    safety_stop_reason = "navigated_away_from_linkedin"
                    safety_stop_detail = (
                        f"Active window/page title '{win_title}' is no longer LinkedIn."
                    )

        if safety_stop_reason is None:
            captcha_detail = self._detect_visible_captcha(win, doc_root, viewport)
            if captcha_detail:
                safety_stop_reason = "captcha_detected"
                safety_stop_detail = captcha_detail

        return (
            win,
            win_title,
            doc_root,
            search_root,
            viewport,
            page_url,
            safety_stop_reason,
            safety_stop_detail,
        )

    def inspect_messaging(self) -> MessagingSnapshot:
        (
            _win,
            win_title,
            _doc_root,
            search_root,
            viewport,
            page_url,
            safety_stop_reason,
            safety_stop_detail,
        ) = self._inspect_page_safety(require_messaging_path=True)

        conv_list_rect: Optional[ScreenRect] = None
        row_viewport = viewport
        rows: list[ConversationRow] = []
        if safety_stop_reason is None:
            conv_list = self._find_conversation_list(search_root)
            if conv_list is not None:
                raw_cl_rect = _safe_rect(conv_list)
                if raw_cl_rect is not None and raw_cl_rect.width >= 80 and raw_cl_rect.height >= 44:
                    conv_list_rect = raw_cl_rect
                    row_viewport = _intersect_rects(viewport, raw_cl_rect)
                rows = self._rows_from_list_control(conv_list, viewport=row_viewport)

            if not rows:
                rows = self._rows_via_marker_fallback(search_root, viewport=row_viewport)

        rows.sort(key=lambda r: (r.rect.top, r.rect.left))
        rows = [
            ConversationRow(
                index=idx,
                title=r.title,
                is_active=r.is_active,
                rect=r.rect,
                raw_name=r.raw_name,
            )
            for idx, r in enumerate(rows)
        ]

        active_index: Optional[int] = None
        for r in rows:
            if r.is_active:
                active_index = r.index
                break

        list_rect: Optional[ScreenRect] = None
        if rows:
            list_rect = ScreenRect(
                left=min(r.rect.left for r in rows),
                top=min(r.rect.top for r in rows),
                right=max(r.rect.right for r in rows),
                bottom=max(r.rect.bottom for r in rows),
            )

        filters: list[FilterControl] = []
        filter_menu_button: Optional[FilterControl] = None
        if safety_stop_reason is None:
            filters, filter_menu_button = self._discover_filters(
                search_root, list_rect=conv_list_rect or list_rect, viewport=viewport
            )

        return MessagingSnapshot(
            window_title=win_title,
            rows=tuple(rows),
            active_index=active_index,
            list_rect=list_rect,
            page_url=page_url,
            safety_stop_reason=safety_stop_reason,
            safety_stop_detail=safety_stop_detail,
            filters=tuple(filters),
            filter_menu_button=filter_menu_button,
        )

    def _discover_notification_filters(
        self,
        search_root: Any,
        *,
        viewport: Optional[ScreenRect],
        list_top: Optional[int] = None,
    ) -> list[FilterControl]:
        filters: list[FilterControl] = []
        seen_keys: set[str] = set()
        vp_top = viewport.top if viewport is not None else 0
        # Exclude LinkedIn Global Navigation bar (~top 80px of viewport)
        min_top = vp_top + 70 if viewport is not None and viewport.height > 200 else vp_top
        max_top = (list_top - 2) if list_top is not None and list_top > min_top + 20 else (vp_top + 380)

        scan_limit = max(self.max_walk_nodes, 20000)
        for ctrl in _iter_controls(search_root, max_nodes=scan_limit):
            ctype = _safe_control_type(ctrl)
            if ctype not in _FILTER_CONTROL_TYPES and ctype != "HyperlinkControl":
                continue
            raw_name = _safe_name(ctrl)
            key = match_notification_filter_label(raw_name)
            if key is None or key in seen_keys:
                continue
            raw_rect = _safe_rect(ctrl)
            if raw_rect is None or raw_rect.width < 20 or raw_rect.width > 260 or raw_rect.height < 16 or raw_rect.height > 72:
                continue
            clipped = self._clip_filter_rect(ctrl, raw_rect, viewport)
            if clipped is None:
                continue
            if clipped.top < min_top or clipped.top > max_top:
                continue
            seen_keys.add(key)
            filters.append(
                FilterControl(
                    name=raw_name,
                    canonical_key=key,
                    rect=clipped,
                    is_selected=_safe_is_selected(ctrl, raw_name),
                    is_menu_trigger=False,
                )
            )
        filters.sort(key=lambda f: (f.rect.top, f.rect.left))
        return filters

    def _pick_notification_target_rect(
        self,
        card_ctrl: Any,
        card_rect: ScreenRect,
        viewport: Optional[ScreenRect],
    ) -> ScreenRect:
        """Pick the safe clickable text/link box inside a notification card (avoid avatar & options)."""
        best_rect: Optional[ScreenRect] = None
        best_score = -1
        for desc in _iter_controls(card_ctrl, max_nodes=60):
            ctype = _safe_control_type(desc)
            if ctype not in {"HyperlinkControl", "ButtonControl"}:
                continue
            dname = _safe_name(desc)
            if _NOTIF_ACTION_BUTTON_RE.match(dname):
                continue
            drect = _safe_rect(desc)
            if drect is None:
                continue
            clipped = self._clip_to_viewport(desc, drect, viewport) if drect.width >= 80 and drect.height >= 44 else self._clip_filter_rect(desc, drect, viewport)
            if clipped is None:
                continue
            # Skip narrow left-edge avatar links or right-edge options triggers
            if clipped.width < max(140, int(card_rect.width * 0.30)):
                continue
            if clipped.left >= card_rect.left + int(card_rect.width * 0.72):
                continue
            score = clipped.width * clipped.height
            if any(tok in dname.lower() for tok in ("mention", "comment", "replied", "post", "tagged")):
                score += 50000
            if score > best_score:
                best_score = score
                best_rect = clipped

        if best_rect is not None:
            return best_rect

        # Fallback: safe middle band avoiding left avatar (0..22%) and right "..." menu (76..100%)
        left = card_rect.left + int(card_rect.width * 0.22)
        right = card_rect.left + int(card_rect.width * 0.76)
        top = card_rect.top + int(card_rect.height * 0.16)
        bottom = card_rect.bottom - int(card_rect.height * 0.16)
        if right - left >= 40 and bottom - top >= 20:
            return ScreenRect(left=left, top=top, right=right, bottom=bottom)
        return card_rect

    def _find_primary_content_root(self, search_root: Any) -> tuple[Any, Optional[ScreenRect]]:
        """Locate LinkedIn's 'Primary content' column GroupControl when present."""
        for ctrl in _iter_controls(search_root, max_nodes=4000):
            if _safe_control_type(ctrl) in {"GroupControl", "MainControl", "RegionControl"}:
                if _safe_name(ctrl).lower() == "primary content":
                    rect = _safe_rect(ctrl)
                    if rect is not None and rect.width >= 300:
                        return ctrl, rect
        return search_root, None

    def _discover_notification_items(
        self,
        search_root: Any,
        *,
        viewport: Optional[ScreenRect],
    ) -> list[NotificationItem]:
        vp_top = viewport.top if viewport is not None else 0
        min_top = vp_top + 80 if viewport is not None and viewport.height > 200 else vp_top
        scan_root, primary_rect = self._find_primary_content_root(search_root)
        raw_candidates: list[tuple[Any, ScreenRect, str]] = []
        scan_limit = max(self.max_walk_nodes, 20000)

        # Collect notification card candidates inside Primary content (or full search root)
        for ctrl in _iter_controls(scan_root, max_nodes=scan_limit):
            if ctrl is scan_root and primary_rect is not None:
                continue
            ctype = _safe_control_type(ctrl)
            if ctype not in {"ArticleControl", "ListItemControl", "GroupControl"}:
                continue
            raw_rect = _safe_rect(ctrl)
            if raw_rect is None or raw_rect.width < 260 or raw_rect.height < 48 or raw_rect.height > 720:
                continue
            if primary_rect is not None and raw_rect.width < int(primary_rect.width * 0.75):
                # Inside Primary content, ignore narrow nested snippet boxes / filter pills
                continue
            clipped = self._clip_to_viewport(ctrl, raw_rect, viewport)
            if clipped is None or clipped.top < min_top:
                continue
            text = _collect_control_text(ctrl, max_nodes=80)
            if not text or len(text) < 12 or _NOTIF_BOILERPLATE_RE.match(text):
                continue
            # Ignore filter pill bars (including multi-word labels like 'My posts All Jobs Mentions')
            if _is_filter_bar_text(text) or _has_filter_children(ctrl):
                continue
            raw_candidates.append((ctrl, clipped, text))

        # Drop container wrappers (>=2 cards) and keep only outermost atomic card per notification
        filtered: list[tuple[Any, ScreenRect, str]] = []
        if primary_rect is not None and raw_candidates:
            non_containers = [
                (idx, ctrl, rect, text)
                for idx, (ctrl, rect, text) in enumerate(raw_candidates)
                if sum(
                    1
                    for jdx, (_c2, r2, _t2) in enumerate(raw_candidates)
                    if idx != jdx
                    and r2.top >= rect.top - 4
                    and r2.bottom <= rect.bottom + 4
                    and (r2.width * r2.height) < (rect.width * rect.height) * 0.85
                )
                < 2
            ]
            # Among remaining candidates, drop nested inner snippet cards enclosed inside an outer card
            for idx, ctrl, rect, text in non_containers:
                enclosed = any(
                    idx != jdx
                    and rect.left >= orect.left - 8
                    and rect.right <= orect.right + 8
                    and rect.top >= orect.top - 8
                    and rect.bottom <= orect.bottom + 8
                    and (rect.width * rect.height) < (orect.width * orect.height) * 0.90
                    for jdx, _oc, orect, _ot in non_containers
                )
                if not enclosed:
                    filtered.append((ctrl, rect, text))
        else:
            for idx, (ctrl, rect, text) in enumerate(raw_candidates):
                contains_child = False
                for jdx, (_c2, r2, _t2) in enumerate(raw_candidates):
                    if idx == jdx:
                        continue
                    if (
                        r2.left >= rect.left - 4
                        and r2.right <= rect.right + 4
                        and r2.top >= rect.top - 4
                        and r2.bottom <= rect.bottom + 4
                        and (r2.width * r2.height) < (rect.width * rect.height) * 0.85
                    ):
                        contains_child = True
                        break
                if not contains_child:
                    filtered.append((ctrl, rect, text))

        # When >=2 cards exist, isolate the main notification column without dropping indented top items
        if len(filtered) >= 2:
            clusters: dict[tuple[int, int], list[tuple[Any, ScreenRect, str]]] = {}
            for item in filtered:
                bucket = (round(item[1].left / 80), round(item[1].width / 80))
                clusters.setdefault(bucket, []).append(item)
            best_cluster = max(
                clusters.values(),
                key=lambda group: (
                    len(group),
                    sum(1 for _c, _r, t in group if _NOTIF_TIME_RE.search(t)),
                ),
            )
            if len(best_cluster) >= 2:
                anchor_left = sum(it[1].left for it in best_cluster) / len(best_cluster)
                anchor_width = sum(it[1].width for it in best_cluster) / len(best_cluster)
                column_matched = [
                    it
                    for it in filtered
                    if abs(it[1].left - anchor_left) <= 120
                    and it[1].width >= int(anchor_width * 0.65)
                ]
                if column_matched:
                    filtered = column_matched

        filtered.sort(key=lambda entry: (entry[1].top, entry[1].left))
        deduped: list[NotificationItem] = []
        seen_rects: list[ScreenRect] = []
        for ctrl, rect, text in filtered:
            if any(
                abs(rect.top - prev.top) <= 10 and abs(rect.left - prev.left) <= 10
                for prev in seen_rects
            ):
                continue
            seen_rects.append(rect)
            cleaned = " ".join(text.split()).strip()
            lowered = cleaned.lower()
            is_unread = lowered.startswith("unread notification") or "mark as read" in lowered
            is_mention = (
                "mention" in lowered
                or "tagged you" in lowered
                or "mentioned you" in lowered
            )
            target_rect = self._pick_notification_target_rect(ctrl, rect, viewport)
            deduped.append(
                NotificationItem(
                    index=len(deduped),
                    title=cleaned,
                    rect=rect,
                    target_rect=target_rect,
                    is_unread=is_unread,
                    raw_name=text,
                    is_mention_hint=is_mention,
                )
            )
        return deduped

    def inspect_notifications(self, *, require_linkedin_host: bool = True) -> NotificationSnapshot:
        """Read visible notification cards and filter pills from the active Chrome tab."""
        (
            _win,
            win_title,
            _doc_root,
            search_root,
            viewport,
            page_url,
            safety_stop_reason,
            safety_stop_detail,
        ) = self._inspect_page_safety(
            require_messaging_path=False,
            require_linkedin_host=require_linkedin_host,
        )
        page_kind = classify_linkedin_page(page_url)
        items: list[NotificationItem] = []
        filters: list[FilterControl] = []

        if safety_stop_reason is None:
            items = self._discover_notification_items(search_root, viewport=viewport)
            list_top = min(item.rect.top for item in items) if items else None
            filters = self._discover_notification_filters(
                search_root, viewport=viewport, list_top=list_top
            )

        list_rect: Optional[ScreenRect] = None
        if items:
            list_rect = ScreenRect(
                left=min(i.rect.left for i in items),
                top=min(i.rect.top for i in items),
                right=max(i.rect.right for i in items),
                bottom=max(i.rect.bottom for i in items),
            )

        return NotificationSnapshot(
            window_title=win_title,
            items=tuple(items),
            list_rect=list_rect,
            page_url=page_url,
            page_kind=page_kind,
            safety_stop_reason=safety_stop_reason,
            safety_stop_detail=safety_stop_detail,
            filters=tuple(filters),
        )

    def _discover_clamped_post_toggles(
        self,
        search_root: Any,
        *,
        viewport: Optional[ScreenRect],
        min_top: int,
    ) -> list[ExpandButton]:
        """Detect clamped LinkedIn SDUI post body boxes where '… more' is aria-hidden from UIA."""
        primary_root, _ = self._find_primary_content_root(search_root)
        post_scan_root = primary_root
        for ctrl in _iter_controls(primary_root, max_nodes=2500):
            ctype = _safe_control_type(ctrl)
            cname = _safe_name(ctrl)
            if ctype in {"ListItemControl", "GroupControl", "ArticleControl"} and cname.lower().startswith("feed post"):
                post_scan_root = ctrl
                break

        results: list[ExpandButton] = []
        seen_rects: list[ScreenRect] = []
        for grp in _iter_controls(post_scan_root, max_nodes=250):
            if grp is post_scan_root:
                continue
            if _safe_control_type(grp) != "GroupControl" or _safe_is_offscreen(grp):
                continue
            raw_rect = _safe_rect(grp)
            if raw_rect is None or raw_rect.width < 200 or raw_rect.height < 28 or raw_rect.height > 220:
                continue
            clipped = self._clip_filter_rect(grp, raw_rect, viewport)
            if clipped is None or clipped.top < min_top:
                continue

            has_visible_text = False
            has_hidden_overflow = False
            last_visible_text_idx = -1
            narrow_anchors: list[tuple[int, ScreenRect]] = []
            more_text_nodes: list[tuple[int, ScreenRect]] = []
            visible_links: list[ScreenRect] = []

            for idx, desc in enumerate(_iter_controls(grp, max_nodes=180)):
                dtype = _safe_control_type(desc)
                d_off = _safe_is_offscreen(desc)
                d_rect = _safe_rect(desc)
                if d_rect is None or d_rect.width <= 0 or d_rect.height <= 0:
                    continue
                d_name = _safe_name(desc)

                if dtype == "HyperlinkControl" and not d_off:
                    visible_links.append(d_rect)

                if d_off and dtype in {"TextControl", "HyperlinkControl"}:
                    if d_rect.bottom > clipped.bottom + 30:
                        has_hidden_overflow = True
                    continue

                if not d_off and dtype == "TextControl":
                    stripped = " ".join(d_name.split()).strip()
                    if stripped.lower() in {"more", "see more"} and (
                        d_rect.top >= clipped.bottom - 44 and d_rect.bottom <= clipped.bottom + 8
                    ):
                        more_text_nodes.append((idx, d_rect))
                    elif stripped and not re.match(r"^[\u2026.\s]+$", stripped):
                        if d_rect.top < clipped.bottom + 8 and d_rect.bottom > clipped.top - 4:
                            has_visible_text = True
                            last_visible_text_idx = idx
                    elif (
                        6 <= d_rect.width <= 60
                        and d_rect.height >= 12
                        and d_rect.top >= clipped.bottom - 44
                        and d_rect.bottom <= clipped.bottom + 8
                        and d_rect.left >= clipped.left + 20
                    ):
                        narrow_anchors.append((idx, d_rect))

            if not (has_visible_text and has_hidden_overflow):
                continue

            target: Optional[ScreenRect] = None
            if more_text_nodes:
                mt_rect = more_text_nodes[-1][1]
                target = _refine_expand_rect_to_more(
                    ScreenRect(
                        left=max(clipped.left + 4, mt_rect.left),
                        top=max(clipped.top + 2, mt_rect.top + 1),
                        right=min(clipped.right - 6, mt_rect.right),
                        bottom=min(clipped.bottom - 1, mt_rect.bottom - 1),
                    ),
                    name="more",
                    viewport=viewport,
                    non_expand_links=visible_links,
                    prefer_exact_rect=True,
                )

            if target is None:
                after_text_anchors = [
                    a_rect for a_idx, a_rect in narrow_anchors if a_idx > last_visible_text_idx
                ]
                chosen_anchor = (
                    after_text_anchors[-1]
                    if after_text_anchors
                    else (narrow_anchors[-1][1] if narrow_anchors else None)
                )
                if chosen_anchor is not None:
                    # Target strictly the 'more' word to the right of the '…' node, never '…' or a preceding link.
                    t_left = max(clipped.left + 4, chosen_anchor.right + 2)
                    t_right = min(clipped.right - 6, max(chosen_anchor.right + 60, t_left + 48))
                    t_top = max(clipped.top + 2, chosen_anchor.top + 1)
                    t_bottom = min(clipped.bottom - 1, chosen_anchor.bottom - 1)
                    if t_right - t_left >= 14 and t_bottom - t_top >= 10:
                        target = _refine_expand_rect_to_more(
                            ScreenRect(left=t_left, top=t_top, right=t_right, bottom=t_bottom),
                            name="more",
                            viewport=viewport,
                            non_expand_links=visible_links,
                            prefer_exact_rect=True,
                        )
                else:
                    # Fallback to bottom-right of clamped text block when no ellipsis/more node is exposed
                    fb_left = max(clipped.left + 20, clipped.right - 105)
                    fb_top = max(clipped.top + 4, clipped.bottom - 30)
                    fb = ScreenRect(left=fb_left, top=fb_top, right=clipped.right - 8, bottom=clipped.bottom - 2)
                    refined_fb = _refine_expand_rect_to_more(
                        fb,
                        name="more",
                        viewport=viewport,
                        non_expand_links=visible_links,
                        prefer_exact_rect=True,
                    )
                    overlaps_link = refined_fb is None or any(
                        not (
                            refined_fb.right <= lr.left
                            or refined_fb.left >= lr.right
                            or refined_fb.bottom <= lr.top
                            or refined_fb.top >= lr.bottom
                        )
                        for lr in visible_links
                    )
                    target = None if overlaps_link else refined_fb

            if target is not None and not any(
                abs(target.top - p.top) <= 10 and abs(target.left - p.left) <= 16 for p in seen_rects
            ):
                seen_rects.append(target)
                results.append(ExpandButton(name="… more", rect=target))
        return results

    def inspect_post_expansions(self) -> PostExpansionSnapshot:
        """Inspect a LinkedIn post/page for truncated text expansion controls ('see more' / '…more')."""
        (
            _win,
            win_title,
            _doc_root,
            search_root,
            viewport,
            page_url,
            safety_stop_reason,
            safety_stop_detail,
        ) = self._inspect_page_safety(
            require_messaging_path=False,
            require_linkedin_host=True,
        )
        page_kind = classify_linkedin_page(page_url)
        expand_buttons: list[ExpandButton] = []
        seen_rects: list[ScreenRect] = []
        vp_top = viewport.top if viewport is not None else 0
        min_top = vp_top + 80 if viewport is not None and viewport.height > 200 else vp_top
        scan_limit = max(self.max_walk_nodes, 20000)

        if safety_stop_reason is None:
            raw_candidates: list[tuple[str, str, ScreenRect, bool]] = []
            non_expand_links: list[ScreenRect] = []
            for ctrl in _iter_controls(search_root, max_nodes=scan_limit):
                ctype = _safe_control_type(ctrl)
                if ctype not in {"ButtonControl", "HyperlinkControl", "TextControl"}:
                    continue
                raw_name = _safe_name(ctrl)
                if not raw_name and ctype in {"ButtonControl", "HyperlinkControl"}:
                    raw_name = _collect_control_text(ctrl, max_nodes=8)
                normalized_name = " ".join(raw_name.split())
                raw_rect = _safe_rect(ctrl)
                if raw_rect is None or raw_rect.width <= 0 or raw_rect.height <= 0:
                    continue

                is_expand = bool(
                    normalized_name
                    and not _POST_EXPAND_EXCLUDE_RE.search(normalized_name)
                    and _POST_EXPAND_RE.match(normalized_name)
                )
                if ctype == "HyperlinkControl" and not is_expand:
                    if not _safe_is_offscreen(ctrl):
                        clipped_link = self._clip_filter_rect(ctrl, raw_rect, viewport)
                        if clipped_link is not None and clipped_link.top >= min_top:
                            non_expand_links.append(clipped_link)
                    continue

                if not is_expand:
                    continue
                if raw_rect.width < 16 or raw_rect.height < 12:
                    continue
                clipped = self._clip_filter_rect(ctrl, raw_rect, viewport)
                if clipped is None or clipped.top < min_top:
                    continue
                inner_more = _find_inner_more_text_rect(ctrl, viewport=viewport)
                target_rect = inner_more if inner_more is not None else clipped
                raw_candidates.append(
                    (ctype, normalized_name, target_rect, inner_more is not None)
                )

            fallback_text_candidates: list[ExpandButton] = []
            for ctype, normalized_name, target_rect, prefer_exact in raw_candidates:
                refined = _refine_expand_rect_to_more(
                    target_rect,
                    name=normalized_name,
                    viewport=viewport,
                    non_expand_links=non_expand_links,
                    prefer_exact_rect=prefer_exact,
                )
                if refined is None:
                    continue
                btn = ExpandButton(name=normalized_name, rect=refined)
                if ctype == "TextControl":
                    fallback_text_candidates.append(btn)
                    continue
                if any(
                    abs(refined.top - prev.top) <= 6 and abs(refined.left - prev.left) <= 6
                    for prev in seen_rects
                ):
                    continue
                seen_rects.append(refined)
                expand_buttons.append(btn)

            for btn in fallback_text_candidates:
                if any(
                    abs(btn.rect.top - prev.top) <= 10 and abs(btn.rect.left - prev.left) <= 16
                    for prev in seen_rects
                ):
                    continue
                seen_rects.append(btn.rect)
                expand_buttons.append(btn)

            if not expand_buttons:
                expand_buttons.extend(
                    self._discover_clamped_post_toggles(
                        search_root, viewport=viewport, min_top=min_top
                    )
                )

        expand_buttons.sort(key=lambda b: (b.rect.top, b.rect.left))
        content_rect: Optional[ScreenRect] = None
        if viewport is not None and viewport.width > 120 and viewport.height > 200:
            content_rect = ScreenRect(
                left=viewport.left + int(viewport.width * 0.25),
                top=viewport.top + 90,
                right=viewport.left + int(viewport.width * 0.75),
                bottom=max(viewport.top + 180, viewport.bottom - 40),
            )

        return PostExpansionSnapshot(
            window_title=win_title,
            expand_buttons=tuple(expand_buttons),
            page_url=page_url,
            page_kind=page_kind,
            content_rect=content_rect,
            safety_stop_reason=safety_stop_reason,
            safety_stop_detail=safety_stop_detail,
        )

    def inspect_notification_diagnostics(self) -> list[str]:
        """Collect UIA diagnostics for the Notifications page (filters + card containers)."""
        win = self._find_chrome_window()
        doc_root = self._find_document_root(win)
        search_root = doc_root or win
        viewport = _safe_rect(doc_root) if doc_root is not None else _safe_rect(win)
        lines = [
            f"Matched Chrome window: {_safe_name(win)} ({_safe_rect(win)})",
            f"Document root: {_safe_name(doc_root) if doc_root else '<none>'} (viewport={viewport})",
            f"Omnibox URL: {self._extract_chrome_url(win) or '<unavailable>'}",
        ]
        filter_hits: list[str] = []
        card_hits: list[str] = []
        nodes_seen = 0
        for ctrl in _iter_controls(search_root, max_nodes=max(self.max_walk_nodes, 20000)):
            nodes_seen += 1
            ctype = _safe_control_type(ctrl)
            rect = _safe_rect(ctrl)
            if rect is None:
                continue
            name = _safe_name(ctrl)
            if ctype in (_FILTER_CONTROL_TYPES | {"HyperlinkControl"}) and name and rect.width <= 300 and rect.height <= 80:
                if viewport is None or rect.top < viewport.top + 360:
                    aria = _safe_attr(ctrl, "AriaProperties")
                    filter_hits.append(
                        f"{ctype}: {name[:50]!r} aria={aria[:60]!r} rect=({rect.left},{rect.top}..{rect.right},{rect.bottom})"
                    )
            if ctype in {"ArticleControl", "ListItemControl", "GroupControl", "ListControl"} and rect.width >= 200 and rect.height >= 40:
                txt = (name or _collect_control_text(ctrl, max_nodes=25)).strip()
                if txt and len(card_hits) < 35:
                    card_hits.append(
                        f"{ctype}: ({rect.width}x{rect.height}) rect=({rect.left},{rect.top}..{rect.right},{rect.bottom}) text={txt[:90]!r}"
                    )
        lines.append(f"Total UIA nodes traversed: {nodes_seen}")
        lines.append(f"Header/filter candidates ({len(filter_hits)}):")
        lines.extend(f"  {s}" for s in filter_hits[:25])
        lines.append(f"Card/list candidates ({len(card_hits)}):")
        lines.extend(f"  {s}" for s in card_hits[:35])
        return lines

    def inspect_post_diagnostics(self) -> list[str]:
        """Collect UIA diagnostics on a LinkedIn Post page, including Primary content & '... more' controls."""
        win = self._find_chrome_window()
        doc_root = self._find_document_root(win)
        search_root = doc_root or win
        viewport = _safe_rect(doc_root) if doc_root is not None else _safe_rect(win)
        lines = [
            f"Matched Chrome window: {_safe_name(win)} ({_safe_rect(win)})",
            f"Document root: {_safe_name(doc_root) if doc_root else '<none>'} (viewport={viewport})",
            f"Omnibox URL: {self._extract_chrome_url(win) or '<unavailable>'}",
        ]
        primary_root, primary_rect = self._find_primary_content_root(search_root)
        lines.append(f"Primary content: rect={primary_rect}")
        more_hits: list[str] = []
        primary_interactives: list[str] = []
        nodes_seen = 0
        for ctrl in _iter_controls(search_root, max_nodes=max(self.max_walk_nodes, 20000)):
            nodes_seen += 1
            ctype = _safe_control_type(ctrl)
            name = _safe_name(ctrl)
            child_txt = _collect_control_text(ctrl, max_nodes=6) if ctype in {"ButtonControl", "HyperlinkControl"} and not name else ""
            probe = f"{name} {child_txt}".strip()
            if not probe:
                continue
            low = probe.lower()
            rect = _safe_rect(ctrl)
            aria = _safe_attr(ctrl, "AriaProperties")
            if any(tok in low for tok in ("more", "see ", "…", "...", "expand", "show")):
                more_hits.append(
                    f"{ctype}: name={name[:60]!r}"
                    + (f" child={child_txt[:40]!r}" if child_txt else "")
                    + f" aria={aria[:50]!r} offscreen={_safe_is_offscreen(ctrl)} rect={rect}"
                )
        for ctrl in _iter_controls(primary_root, max_nodes=3000):
            ctype = _safe_control_type(ctrl)
            if ctype not in {"ButtonControl", "HyperlinkControl", "TextControl"}:
                continue
            name = _safe_name(ctrl) or _collect_control_text(ctrl, max_nodes=6)
            if not name:
                continue
            rect = _safe_rect(ctrl)
            if rect is None or (viewport is not None and rect.top > viewport.bottom):
                continue
            if len(primary_interactives) < 50:
                primary_interactives.append(
                    f"{ctype}: {name[:70]!r} rect=({rect.left},{rect.top}..{rect.right},{rect.bottom})"
                )
        lines.append(f"Total UIA nodes traversed: {nodes_seen}")
        lines.append(f"Controls matching more/see/ellipsis/expand ({len(more_hits)}):")
        lines.extend(f"  {s}" for s in more_hits[:45])

        # Also dump every node inside the FIRST 'Feed post...' card so invisible/unlabeled expand triggers show up
        first_post = None
        for ctrl in _iter_controls(primary_root, max_nodes=2500):
            ctype = _safe_control_type(ctrl)
            cname = _safe_name(ctrl)
            if ctype in {"ListItemControl", "GroupControl", "ArticleControl"} and cname.lower().startswith("feed post"):
                first_post = ctrl
                break
        if first_post is not None:
            lines.append(f"First Feed post tree ({_safe_name(first_post)[:60]!r}, rect={_safe_rect(first_post)}):")
            post_nodes = 0
            for ctrl in _iter_controls(first_post, max_nodes=160):
                post_nodes += 1
                ctype = _safe_control_type(ctrl)
                cname = _safe_name(ctrl)
                rect = _safe_rect(ctrl)
                aid = _safe_attr(ctrl, "AutomationId")
                aria = _safe_attr(ctrl, "AriaProperties")
                lines.append(
                    f"  [{post_nodes}] {ctype}: name={cname[:65]!r} aid={aid[:30]!r} "
                    f"off={_safe_is_offscreen(ctrl)} rect={rect} aria={aria[:45]!r}"
                )
        else:
            lines.append(f"First controls inside Primary content ({len(primary_interactives)}):")
            lines.extend(f"  {s}" for s in primary_interactives[:50])
        return lines
