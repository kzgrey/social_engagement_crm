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


def is_linkedin_messaging_url(url: str) -> bool:
    """Return True when the URL is on linkedin.com under the /messaging path."""
    raw = (url or "").strip()
    if not raw:
        return False
    if "://" not in raw:
        raw = f"https://{raw}"
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return False
    host = (parsed.hostname or "").lower()
    if host != "linkedin.com" and not host.endswith(".linkedin.com"):
        return False
    path = parsed.path or "/"
    return path == "/messaging" or path.startswith("/messaging/")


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
                and "expanded=" in aria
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

    def inspect_messaging(self) -> MessagingSnapshot:
        win = self._find_chrome_window()
        win_title = _safe_name(win) or "Google Chrome"

        doc_root = self._find_document_root(win)
        search_root = doc_root or win
        viewport = _safe_rect(doc_root) if doc_root is not None else _safe_rect(win)
        page_url = self._extract_chrome_url(win)

        safety_stop_reason: Optional[str] = None
        safety_stop_detail: Optional[str] = None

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

        if safety_stop_reason is None:
            captcha_detail = self._detect_visible_captcha(win, doc_root, viewport)
            if captcha_detail:
                safety_stop_reason = "captcha_detected"
                safety_stop_detail = captcha_detail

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
