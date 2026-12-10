from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import re
import sys
from typing import Any, Iterator, Optional, Protocol

from kass_collector_automation.mouse import ScreenRect


_ACTIVE_MARKER = ". Active conversation"
_DETAILS_MARKER = ". Press return to go to conversation details"


@dataclass(frozen=True)
class ConversationRow:
    index: int
    title: str
    is_active: bool
    rect: ScreenRect
    raw_name: str


@dataclass(frozen=True)
class MessagingSnapshot:
    window_title: str
    rows: tuple[ConversationRow, ...]
    active_index: Optional[int]
    list_rect: Optional[ScreenRect]


class MessagingUIBackend(Protocol):
    def focus_chrome_window(self) -> str: ...

    def inspect_messaging(self) -> MessagingSnapshot: ...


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

    def _find_chrome_window(self):
        root = self._auto.GetRootControl()
        fallback = None
        for win in root.GetChildren():
            if win.ClassName != "Chrome_WidgetWin_1":
                continue
            title = (win.Name or "").strip()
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
        return str(win.Name or "Google Chrome")

    def inspect_messaging(self) -> MessagingSnapshot:
        win = self._find_chrome_window()
        win_title = str(win.Name or "Google Chrome")

        doc_root = None
        for ctrl in _iter_controls(win, max_depth=8, max_nodes=800):
            try:
                if getattr(ctrl, "ControlTypeName", None) == "DocumentControl":
                    doc_root = ctrl
                    break
            except Exception:
                continue

        search_root = doc_root or win
        rows: list[ConversationRow] = []
        seen_rects: set[tuple[int, int, int, int]] = set()

        for ctrl in _iter_controls(search_root, max_nodes=self.max_walk_nodes):
            try:
                name = (ctrl.Name or "").strip()
            except Exception:
                continue
            if not name or _DETAILS_MARKER.lower() not in name.lower():
                continue

            try:
                rect_obj = ctrl.BoundingRectangle
            except Exception:
                continue
            if rect_obj is None:
                continue
            rect = ScreenRect(
                left=int(rect_obj.left),
                top=int(rect_obj.top),
                right=int(rect_obj.right),
                bottom=int(rect_obj.bottom),
            )
            if rect.width < 80 or rect.height < 30:
                continue
            try:
                if getattr(ctrl, "IsOffscreen", False):
                    continue
            except Exception:
                pass

            rect_key = (rect.left, rect.top, rect.right, rect.bottom)
            if rect_key in seen_rects:
                continue
            seen_rects.add(rect_key)

            is_active = _ACTIVE_MARKER.lower() in name.lower()
            rows.append(
                ConversationRow(
                    index=len(rows),
                    title=clean_conversation_row_title(name),
                    is_active=is_active,
                    rect=rect,
                    raw_name=name,
                )
            )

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

        return MessagingSnapshot(
            window_title=win_title,
            rows=tuple(rows),
            active_index=active_index,
            list_rect=list_rect,
        )
