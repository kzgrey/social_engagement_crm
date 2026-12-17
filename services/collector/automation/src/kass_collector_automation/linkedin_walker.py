from __future__ import annotations

from dataclasses import dataclass
import random
import re
import time
from typing import Callable, Optional

from kass_canonical import SyncCheckpoint
from kass_contracts import canonicalize_linkedin_thread_id
from kass_collector_automation.checkpoint import CheckpointStore, InMemoryCheckpointStore
from kass_collector_automation.mouse import (
    InputBackend,
    ScreenRect,
    pick_random_screen_point,
    pick_safe_target_point,
)
from kass_collector_automation.receiver_client import (
    CaptureReceipt,
    KnownCaptures,
    ReceiverClient,
    wait_for_new_capture,
)
from kass_collector_automation.windows_chrome_uia import (
    ConversationRow,
    FilterControl,
    MessagingSnapshot,
    MessagingUIBackend,
    extract_thread_id_from_url,
    is_linkedin_url,
    match_filter_label,
)


DEFAULT_MESSAGING_URL = "https://www.linkedin.com/messaging/"
_AUTH_OR_CHECKPOINT_PATHS = ("/checkpoint", "/login", "/uas/", "/authwall", "/challenge")
DEFAULT_LINKEDIN_FILTERS: tuple[str, ...] = (
    "Focused",
    "Other",
    "Archived",
    "Spam",
)
_TOGGLE_FILTER_KEYS = frozenset({"unread", "my connections", "inmail", "starred", "jobs"})


@dataclass(frozen=True)
class WalkConfig:
    max_conversations: int = 10
    min_delay_s: float = 4.0
    max_delay_s: float = 9.0
    capture_timeout_s: float = 20.0
    transition_timeout_s: float = 8.0
    hotkey: str = "ctrl+shift+y"
    platform_connection_id: str = "linkedin-chrome-default"
    stop_on_seen: bool = False
    max_scroll_attempts: int = 3
    scroll_ticks_per_attempt: int = -4
    wander_probability: float = 0.20
    wander_min_points: int = 0
    wander_max_points: int = 3
    resume_from_checkpoint: bool = False
    resume_target: str = ""
    max_resume_scrolls: int = 80
    resume_stagnant_limit: int = 8
    reload_hotkey: str = "ctrl+r"
    reload_settle_min_s: float = 2.5
    reload_settle_max_s: float = 4.5
    reload_timeout_s: float = 20.0
    filters: tuple[str, ...] = DEFAULT_LINKEDIN_FILTERS
    seen_streak_limit: int = 15
    max_scrolls_per_filter: int = 80
    max_stagnant_scrolls_per_filter: int = 5
    skip_known_threads: bool = False
    messaging_url: str = DEFAULT_MESSAGING_URL
    navigate_if_needed: bool = False


def _can_auto_navigate_to_messaging(url: Optional[str]) -> bool:
    if not url or not is_linkedin_url(url):
        return False
    lowered = url.lower()
    return not any(tok in lowered for tok in _AUTH_OR_CHECKPOINT_PATHS)


def normalize_row_fingerprint(raw_title: str) -> str:
    """Normalize a UIA sidebar row string, stripping volatile LinkedIn status/accessibility text."""
    text = (raw_title or "").strip()
    text = re.sub(
        r"^(?:Status is (?:online|reachable|offline|away)\s*)+",
        "",
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(r"\.\s*Active conversation\b", "", text, flags=re.IGNORECASE)
    text = re.sub(
        r"\.\s*Press return to go to conversation details.*$",
        "",
        text,
        flags=re.IGNORECASE,
    )
    return " ".join(text.split()).lower()


def _fingerprint_matches(row_fp: str, target_fp: str, *, substring: bool = False) -> bool:
    if not row_fp or not target_fp:
        return False
    if substring:
        return target_fp in row_fp
    if row_fp == target_fp:
        return True
    prefix_len = min(len(row_fp), len(target_fp), 24)
    return prefix_len >= 18 and row_fp[:prefix_len] == target_fp[:prefix_len]


@dataclass(frozen=True)
class WalkSummary:
    captured_count: int
    captured_thread_ids: tuple[str, ...]
    stopped_reason: str
    filters_visited: tuple[str, ...] = ()
    skipped_count: int = 0


class LinkedInConversationWalker:
    """Captures active LinkedIn conversations via extension shortcut and advances via native mouse input."""

    RESOURCE_TYPE = "conversation"
    SCOPE_KEY = "linkedin-messaging-inbox"

    def __init__(
        self,
        *,
        ui: MessagingUIBackend,
        input_backend: InputBackend,
        receiver: ReceiverClient,
        checkpoint_store: CheckpointStore | None = None,
        config: WalkConfig | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        monotonic_fn: Callable[[], float] = time.monotonic,
        rng: random.Random | None = None,
    ) -> None:
        self.ui = ui
        self.input_backend = input_backend
        self.receiver = receiver
        self.checkpoint_store = checkpoint_store or InMemoryCheckpointStore()
        self.config = config or WalkConfig()
        self.sleep = sleep_fn
        self.monotonic = monotonic_fn
        self.rng = rng or random.Random()

    def _wait_for_new_capture(self, previous_id: Optional[str]) -> CaptureReceipt:
        return wait_for_new_capture(
            self.receiver,
            previous_id,
            timeout_s=self.config.capture_timeout_s,
            sleep_fn=self.sleep,
            monotonic_fn=self.monotonic,
        )

    def _find_next_row(self, previous_active_title: str) -> Optional[ConversationRow]:
        snapshot = self.ui.inspect_messaging()
        if snapshot.active_index is not None:
            next_idx = snapshot.active_index + 1
            if next_idx < len(snapshot.rows):
                return snapshot.rows[next_idx]

        # If at bottom of visible window (or next row is occluded), scroll sidebar list down
        if snapshot.list_rect is not None:
            sx, sy = pick_safe_target_point(snapshot.list_rect, rng=self.rng)
            self.input_backend.move_mouse_human(sx, sy)
            for _ in range(self.config.max_scroll_attempts):
                self.input_backend.scroll_wheel(self.config.scroll_ticks_per_attempt)
                self.sleep(self.rng.uniform(0.7, 1.3))
                after = self.ui.inspect_messaging()
                if after.active_index is not None and after.active_index + 1 < len(after.rows):
                    return after.rows[after.active_index + 1]
                # Fallback if active row scrolled out of view: pick first row past previous title
                prev_fp = normalize_row_fingerprint(previous_active_title)
                for idx, row in enumerate(after.rows):
                    if (
                        row.title == previous_active_title
                        or _fingerprint_matches(normalize_row_fingerprint(row.title), prev_fp)
                    ) and idx + 1 < len(after.rows):
                        return after.rows[idx + 1]
        return None

    def _inspect_resilient(self, *, retries: int = 3) -> MessagingSnapshot:
        """Call ui.inspect_messaging() while retrying transient Win32 UIA COMError glitches."""
        for attempt in range(retries):
            try:
                return self.ui.inspect_messaging()
            except Exception as exc:
                if "COMError" in type(exc).__name__ and attempt + 1 < retries:
                    self.sleep(0.25)
                    continue
                raise
        return self.ui.inspect_messaging()

    def _wait_for_active_change(
        self, previous_title: str, *, previous_url: Optional[str] = None
    ) -> Optional[MessagingSnapshot]:
        deadline = self.monotonic() + self.config.transition_timeout_s
        prev_tid = extract_thread_id_from_url(previous_url)
        settled_snap: Optional[MessagingSnapshot] = None
        url_wait_deadline: Optional[float] = None
        while self.monotonic() < deadline:
            snap = self._inspect_resilient()
            if snap.safety_stop_reason:
                return snap
            cur_tid = extract_thread_id_from_url(snap.page_url)
            title_changed = False
            if snap.active_index is not None:
                active_row = snap.rows[snap.active_index]
                if active_row.title and active_row.title != previous_title:
                    title_changed = True
            url_changed = bool(cur_tid and prev_tid and cur_tid != prev_tid)
            if title_changed or url_changed:
                if not prev_tid or not cur_tid or cur_tid != prev_tid:
                    return snap
                # Active row updated before Chrome's Omnibox URL settled; wait briefly
                # so callers (e.g. --skip-known-threads) do not read the previous URL.
                settled_snap = snap
                if url_wait_deadline is None:
                    url_wait_deadline = min(deadline, self.monotonic() + 1.2)
                elif self.monotonic() >= url_wait_deadline:
                    return snap
            elif settled_snap is not None and url_wait_deadline is not None:
                if self.monotonic() >= url_wait_deadline:
                    return settled_snap
            self.sleep(0.35)
        return settled_snap

    def _load_checkpoint_state(self) -> tuple[list[str], list[str], str, str]:
        existing = self.checkpoint_store.get(
            self.config.platform_connection_id, self.RESOURCE_TYPE, self.SCOPE_KEY
        )
        if not existing:
            return [], [], "", ""
        data = existing.checkpoint_data or {}
        seen_ids = (
            [str(x) for x in data["seen_thread_ids"]]
            if isinstance(data.get("seen_thread_ids"), list)
            else []
        )
        seen_fps = (
            [str(x) for x in data["seen_fingerprints"]]
            if isinstance(data.get("seen_fingerprints"), list)
            else []
        )
        last_fp = str(
            data.get("last_fingerprint")
            or normalize_row_fingerprint(str(data.get("last_uia_title") or ""))
        )
        fallback_title = str(data.get("last_title") or "")
        return seen_ids, seen_fps, last_fp, fallback_title

    def _save_checkpoint(
        self,
        thread_id: str,
        receipt_title: Optional[str],
        uia_title: str,
        seen_ids: list[str],
        seen_fps: list[str],
    ) -> None:
        if thread_id not in seen_ids:
            seen_ids.append(thread_id)
        fp = normalize_row_fingerprint(uia_title)
        if fp and fp not in seen_fps:
            seen_fps.append(fp)

        # Keep generous trailing history in checkpoint across filters & sessions
        bounded_ids = seen_ids[-10000:]
        bounded_fps = seen_fps[-10000:]
        self.checkpoint_store.save(
            SyncCheckpoint(
                platform_connection_id=self.config.platform_connection_id,
                resource_type=self.RESOURCE_TYPE,
                scope_key=self.SCOPE_KEY,
                checkpoint_data={
                    "last_thread_id": thread_id,
                    "last_title": receipt_title or "",
                    "last_uia_title": uia_title,
                    "last_fingerprint": fp,
                    "seen_thread_ids": bounded_ids,
                    "seen_fingerprints": bounded_fps,
                },
            )
        )

    def _cursor_inside(self, rect: ScreenRect) -> bool:
        cx, cy = self.input_backend.get_cursor_pos()
        return rect.left <= cx <= rect.right and rect.top <= cy <= rect.bottom

    def _resume_to_checkpoint(
        self,
        *,
        last_fp: str,
        seen_fps: list[str],
        fallback_title: str,
        log: Callable[[str], None],
    ) -> Optional[str]:
        """Scroll LinkedIn Messaging down to the last checkpointed row and select the next row."""
        explicit_target = normalize_row_fingerprint(self.config.resume_target)
        use_substring = bool(explicit_target)

        targets: list[str] = []
        if explicit_target:
            targets.append(explicit_target)
        else:
            if last_fp:
                targets.append(last_fp)
            for fp in reversed(seen_fps):
                if fp and fp not in targets:
                    targets.append(fp)
            fb_norm = normalize_row_fingerprint(fallback_title)
            if fb_norm and "messaging | linkedin" not in fb_norm and fb_norm not in targets:
                targets.append(fb_norm)
                use_substring = True

        if not targets:
            log("No prior resume target in checkpoint; starting from current active row.")
            return None

        log(f"Resuming walk: scrolling sidebar to locate '{targets[0][:60]}'...")
        last_tail_sig: tuple[str, ...] = ()
        stagnant = 0

        for scroll_idx in range(self.config.max_resume_scrolls + 1):
            snap = self.ui.inspect_messaging()
            if snap.safety_stop_reason:
                log(
                    f"Safety stop ({snap.safety_stop_reason}): "
                    f"{snap.safety_stop_detail or 'aborted'}"
                )
                return snap.safety_stop_reason

            if not snap.rows:
                return "resume_target_not_found"

            row_fps = [normalize_row_fingerprint(r.title) for r in snap.rows]
            matched_idx: Optional[int] = None
            for idx in range(len(snap.rows) - 1, -1, -1):
                rfp = row_fps[idx]
                for target_idx, target in enumerate(targets):
                    # Use substring only for explicit --resume-target or receipt fallback title
                    allow_sub = use_substring and (bool(explicit_target) or target_idx == len(targets) - 1)
                    if _fingerprint_matches(rfp, target, substring=allow_sub):
                        matched_idx = idx
                        break
                if matched_idx is not None:
                    break

            if matched_idx is not None and matched_idx + 1 < len(snap.rows):
                next_row = snap.rows[matched_idx + 1]
                matched_row = snap.rows[matched_idx]
                log(
                    f"  Found checkpoint row '{matched_row.title[:50]}' after {scroll_idx} scroll(s); "
                    f"selecting next row '{next_row.title[:50]}'..."
                )
                if snap.active_index != next_row.index:
                    prev_active = (
                        snap.rows[snap.active_index].title if snap.active_index is not None else ""
                    )
                    tx, ty = pick_safe_target_point(next_row.rect, rng=self.rng)
                    self.input_backend.move_mouse_human(tx, ty)
                    self.input_backend.click_left()
                    after = self._wait_for_active_change(prev_active)
                    if after is not None and after.safety_stop_reason:
                        return after.safety_stop_reason
                    self.sleep(self.rng.uniform(0.7, 1.3))
                return None

            sig = tuple(row_fps[-3:])
            if sig == last_tail_sig:
                stagnant += 1
            else:
                stagnant = 0
                last_tail_sig = sig

            if stagnant >= self.config.resume_stagnant_limit:
                if matched_idx is not None and matched_idx + 1 >= len(snap.rows):
                    log("Checkpoint is already at the bottom of the conversation list.")
                    return "end_of_list"
                log("Reached end of conversation list without finding resume checkpoint.")
                return "resume_target_not_found"

            if scroll_idx >= self.config.max_resume_scrolls or snap.list_rect is None:
                return "resume_target_not_found"

            if not self._cursor_inside(snap.list_rect):
                sx, sy = pick_safe_target_point(snap.list_rect, rng=self.rng)
                self.input_backend.move_mouse_human(sx, sy)

            self.input_backend.scroll_wheel(self.config.scroll_ticks_per_attempt - 1)
            self.sleep(self.rng.uniform(0.85, 1.50))

        return "resume_target_not_found"

    def _maybe_wander_mouse(
        self, next_row: ConversationRow, *, log: Callable[[str], None]
    ) -> None:
        if self.config.wander_probability <= 0.0:
            return
        if self.rng.random() >= self.config.wander_probability:
            return

        n_points = self.rng.randint(self.config.wander_min_points, self.config.wander_max_points)
        if n_points <= 0:
            return

        get_bounds = getattr(self.input_backend, "get_screen_bounds", None)
        if callable(get_bounds):
            bounds = get_bounds()
        else:
            bounds = ScreenRect(
                left=max(0, next_row.rect.left - 80),
                top=max(0, next_row.rect.top - 240),
                right=next_row.rect.right + 900,
                bottom=next_row.rect.bottom + 360,
            )

        log(f"  Moving mouse across {n_points} random screen point(s)...")
        for _ in range(n_points):
            wx, wy = pick_random_screen_point(bounds, rng=self.rng)
            self.input_backend.move_mouse_human(wx, wy)
            self.sleep(self.rng.uniform(0.15, 0.70))

    def reload_messaging(self, *, log: Callable[[str], None]) -> MessagingSnapshot:
        """Reload (or navigate back to) LinkedIn Messaging cleanly and wait for the sidebar to settle."""
        before = self.ui.inspect_messaging()
        if before.safety_stop_reason:
            if (
                self.config.navigate_if_needed
                and before.safety_stop_reason == "navigated_away_from_messaging"
                and _can_auto_navigate_to_messaging(before.page_url)
            ):
                log(
                    f"Navigating Chrome from '{before.page_url}' to "
                    f"{self.config.messaging_url} via Omnibox (ctrl+l)..."
                )
                self.input_backend.press_hotkey("ctrl+l")
                self.sleep(self.rng.uniform(0.20, 0.45))
                self.input_backend.type_text(self.config.messaging_url)
                self.sleep(self.rng.uniform(0.15, 0.35))
                self.input_backend.press_hotkey("enter")
            else:
                log(
                    f"Safety stop before reload ({before.safety_stop_reason}): "
                    f"{before.safety_stop_detail or 'aborted'}"
                )
                return before
        else:
            log(f"Reloading LinkedIn Messaging ({self.config.reload_hotkey})...")
            self.input_backend.press_hotkey(self.config.reload_hotkey)

        settle_s = self.rng.uniform(self.config.reload_settle_min_s, self.config.reload_settle_max_s)
        self.sleep(settle_s)

        deadline = self.monotonic() + self.config.reload_timeout_s
        last_snap = self._inspect_resilient()
        while self.monotonic() < deadline:
            if last_snap.safety_stop_reason == "captcha_detected":
                return last_snap
            if (
                last_snap.safety_stop_reason
                and not (
                    self.config.navigate_if_needed
                    and last_snap.safety_stop_reason == "navigated_away_from_messaging"
                )
            ):
                return last_snap
            if last_snap.safety_stop_reason is None and last_snap.rows:
                return last_snap
            self.sleep(0.5)
            last_snap = self._inspect_resilient()
        return last_snap

    def _wait_for_filter_settled(
        self, target_key: str, prior_sig: tuple[str, ...]
    ) -> MessagingSnapshot:
        self.sleep(self.rng.uniform(1.2, 2.2))
        deadline = self.monotonic() + min(self.config.transition_timeout_s, 5.0)
        snap = self._inspect_resilient()
        while self.monotonic() < deadline:
            if snap.safety_stop_reason:
                return snap
            sig = tuple(normalize_row_fingerprint(r.title) for r in snap.rows[:3])
            matched = next((f for f in snap.filters if f.canonical_key == target_key), None)
            if sig != prior_sig or (matched is not None and matched.is_selected):
                return snap
            self.sleep(0.35)
            snap = self._inspect_resilient()
        return snap

    def _click_control(self, ctrl: FilterControl) -> None:
        tx, ty = pick_safe_target_point(ctrl.rect, rng=self.rng)
        self.input_backend.move_mouse_human(tx, ty)
        self.input_backend.click_left()

    def _deactivate_toggle_filters(
        self, active_toggles: list[str], *, log: Callable[[str], None]
    ) -> Optional[str]:
        if not active_toggles:
            return None
        snap = self.ui.inspect_messaging()
        if snap.safety_stop_reason:
            return snap.safety_stop_reason
        while active_toggles:
            toggle_key = active_toggles.pop(0)
            ctrl = next(
                (f for f in snap.filters if f.canonical_key == toggle_key and f.is_selected),
                None,
            )
            if ctrl is not None:
                log(f"  Resetting toggle filter '{ctrl.name}'...")
                prior_sig = tuple(normalize_row_fingerprint(r.title) for r in snap.rows[:3])
                self._click_control(ctrl)
                snap = self._wait_for_filter_settled(toggle_key, prior_sig)
                if snap.safety_stop_reason:
                    return snap.safety_stop_reason
        return None

    def _select_filter(
        self,
        filter_name: str,
        active_toggles: list[str],
        *,
        log: Callable[[str], None],
    ) -> tuple[bool, Optional[str]]:
        stop_reason = self._deactivate_toggle_filters(active_toggles, log=log)
        if stop_reason:
            return False, stop_reason

        target_key, _ = match_filter_label(filter_name)
        target_key = target_key or filter_name.strip().lower()
        snap = self._inspect_resilient()
        if snap.safety_stop_reason:
            return False, snap.safety_stop_reason

        prior_sig = tuple(normalize_row_fingerprint(r.title) for r in snap.rows[:3])
        direct = next((f for f in snap.filters if f.canonical_key == target_key), None)
        if direct is not None:
            if direct.is_selected:
                if direct.is_expanded or (
                    snap.filter_menu_button is not None and snap.filter_menu_button.is_expanded
                ):
                    self.input_backend.press_hotkey("escape")
                    self.sleep(0.35)
                log(f"Filter '{filter_name}' is already selected.")
                return True, None
            if snap.filter_menu_button is not None and snap.filter_menu_button.is_expanded:
                self.input_backend.press_hotkey("escape")
                self.sleep(0.35)
            log(f"Selecting filter '{direct.name}'...")
            self._click_control(direct)
            after = self._wait_for_filter_settled(target_key, prior_sig)
            if after.safety_stop_reason:
                return False, after.safety_stop_reason
            if target_key in _TOGGLE_FILTER_KEYS:
                active_toggles.append(target_key)
            return True, None

        inspect_menu_fn = getattr(self.ui, "inspect_filter_menu_items", None)
        if snap.filter_menu_button is not None and callable(inspect_menu_fn):
            if not snap.filter_menu_button.is_expanded:
                log(
                    f"Opening filter menu '{snap.filter_menu_button.name}' to locate '{filter_name}'..."
                )
                self._click_control(snap.filter_menu_button)
                self.sleep(self.rng.uniform(0.6, 1.1))
            else:
                log(
                    f"Using open filter menu '{snap.filter_menu_button.name}' to locate '{filter_name}'..."
                )
            menu_items = inspect_menu_fn()
            choice = next((m for m in menu_items if m.canonical_key == target_key), None)
            if choice is not None:
                log(f"Selecting menu filter '{choice.name}'...")
                self._click_control(choice)
                after = self._wait_for_filter_settled(target_key, prior_sig)
                if after.safety_stop_reason:
                    return False, after.safety_stop_reason
                if target_key in _TOGGLE_FILTER_KEYS:
                    active_toggles.append(target_key)
                return True, None
            self.input_backend.press_hotkey("escape")
            self.sleep(self.rng.uniform(0.3, 0.6))

        log(f"Filter '{filter_name}' not visible in LinkedIn UI; skipping.")
        return False, None

    def _load_known_thread_ids(self, seen_threads: list[str]) -> set[str]:
        known_ids: set[str] = set()
        for raw_tid in seen_threads:
            known_ids.add(raw_tid)
            canon = canonicalize_linkedin_thread_id(raw_tid)
            if canon:
                known_ids.add(canon)

        get_known_fn = getattr(self.receiver, "get_known_captures", None)
        if callable(get_known_fn):
            try:
                known: KnownCaptures = get_known_fn()
                known_ids.update(known.thread_ids)
            except Exception:
                pass
        return known_ids

    def sync_uncaptured(self, *, log: Callable[[str], None] = print) -> WalkSummary:
        """Reload LinkedIn Messaging, iterate all filters, and capture only uncaptured conversations."""
        win_title = self.ui.focus_chrome_window()
        log(f"Attached to Chrome window: {win_title}")

        seen_threads, seen_fps, _last_fp, _fallback_title = self._load_checkpoint_state()
        seen_fps_set = set(seen_fps)
        known_thread_ids = self._load_known_thread_ids(seen_threads)
        captured_ids: list[str] = []
        filters_visited: list[str] = []
        skipped_count = 0
        stopped_reason = "all_filters_synced"

        reloaded = self.reload_messaging(log=log)
        if reloaded.safety_stop_reason:
            log(
                f"Safety stop ({reloaded.safety_stop_reason}): "
                f"{reloaded.safety_stop_detail or 'aborted'}"
            )
            return WalkSummary(
                captured_count=0,
                captured_thread_ids=(),
                stopped_reason=reloaded.safety_stop_reason,
                filters_visited=(),
                skipped_count=0,
            )

        active_toggles: list[str] = []
        filters_to_check = self.config.filters or DEFAULT_LINKEDIN_FILTERS

        for filter_name in filters_to_check:
            if len(captured_ids) >= self.config.max_conversations:
                stopped_reason = "max_conversations_reached"
                break

            selected, stop_reason = self._select_filter(
                filter_name, active_toggles, log=log
            )
            if stop_reason:
                stopped_reason = stop_reason
                break
            if not selected:
                continue

            filters_visited.append(filter_name)
            visited_fps_in_filter: set[str] = set()
            seen_streak = 0
            stagnant_scrolls = 0
            scroll_count = 0
            last_tail_sig: tuple[str, ...] = ()

            while len(captured_ids) < self.config.max_conversations:
                snap = self._inspect_resilient()
                if snap.safety_stop_reason:
                    log(
                        f"Safety stop ({snap.safety_stop_reason}): "
                        f"{snap.safety_stop_detail or 'aborted'}"
                    )
                    stopped_reason = snap.safety_stop_reason
                    return WalkSummary(
                        captured_count=len(captured_ids),
                        captured_thread_ids=tuple(captured_ids),
                        stopped_reason=stopped_reason,
                        filters_visited=tuple(filters_visited),
                        skipped_count=skipped_count,
                    )

                if not snap.rows:
                    log(f"  No conversations visible under '{filter_name}'.")
                    break

                row_fps = [normalize_row_fingerprint(r.title) for r in snap.rows]
                next_candidate: Optional[tuple[ConversationRow, str]] = None
                for row, rfp in zip(snap.rows, row_fps):
                    if not rfp or rfp in visited_fps_in_filter:
                        continue
                    next_candidate = (row, rfp)
                    break

                if next_candidate is None:
                    sig = tuple(row_fps[-3:])
                    if sig == last_tail_sig:
                        stagnant_scrolls += 1
                    else:
                        stagnant_scrolls = 0
                        last_tail_sig = sig

                    if (
                        stagnant_scrolls >= self.config.max_stagnant_scrolls_per_filter
                        or scroll_count >= self.config.max_scrolls_per_filter
                        or snap.list_rect is None
                    ):
                        log(f"  Finished scanning '{filter_name}'.")
                        break

                    if not self._cursor_inside(snap.list_rect):
                        sx, sy = pick_safe_target_point(snap.list_rect, rng=self.rng)
                        self.input_backend.move_mouse_human(sx, sy)
                    self.input_backend.scroll_wheel(self.config.scroll_ticks_per_attempt - 1)
                    scroll_count += 1
                    self.sleep(self.rng.uniform(0.85, 1.45))
                    continue

                row, row_fp = next_candidate
                visited_fps_in_filter.add(row_fp)

                if row_fp in seen_fps_set:
                    seen_streak += 1
                    skipped_count += 1
                    log(
                        f"  [skip] Already captured '{row.title[:55]}' "
                        f"(streak={seen_streak}"
                        + (
                            f"/{self.config.seen_streak_limit}"
                            if self.config.seen_streak_limit > 0
                            else ""
                        )
                        + ")"
                    )
                    if (
                        self.config.seen_streak_limit > 0
                        and seen_streak >= self.config.seen_streak_limit
                    ):
                        log(
                            f"  Reached {self.config.seen_streak_limit} consecutive already-captured rows "
                            f"in '{filter_name}'; moving to next filter."
                        )
                        break
                    continue

                seen_streak = 0
                current_url = snap.page_url
                prev_url_tid = extract_thread_id_from_url(snap.page_url)
                clicked_row = not row.is_active
                active_title = (
                    snap.rows[snap.active_index].title if snap.active_index is not None else ""
                )
                if clicked_row:
                    self._maybe_wander_mouse(row, log=log)
                    tx, ty = pick_safe_target_point(row.rect, rng=self.rng)
                    log(f"  Selecting uncaptured row '{row.title[:55]}' at ({tx}, {ty})...")
                    self.input_backend.move_mouse_human(tx, ty)
                    self.input_backend.click_left()
                    after_click = self._wait_for_active_change(
                        active_title,
                        previous_url=current_url if self.config.skip_known_threads else None,
                    )
                    if after_click is not None:
                        if after_click.safety_stop_reason:
                            stopped_reason = after_click.safety_stop_reason
                            return WalkSummary(
                                captured_count=len(captured_ids),
                                captured_thread_ids=tuple(captured_ids),
                                stopped_reason=stopped_reason,
                                filters_visited=tuple(filters_visited),
                                skipped_count=skipped_count,
                            )
                        current_url = after_click.page_url or current_url

                if self.config.skip_known_threads:
                    url_tid = extract_thread_id_from_url(current_url)
                    url_identifies_row = bool(url_tid) and (
                        not clicked_row or url_tid != prev_url_tid
                    )
                    if url_identifies_row and url_tid in known_thread_ids:
                        seen_streak += 1
                        skipped_count += 1
                        seen_fps_set.add(row_fp)
                        self._save_checkpoint(
                            url_tid, row.title, row.title, seen_threads, seen_fps
                        )
                        log(f"  [skip] Known thread {url_tid} ('{row.title[:50]}'); cached fingerprint.")
                        if (
                            self.config.seen_streak_limit > 0
                            and seen_streak >= self.config.seen_streak_limit
                        ):
                            break
                        continue

                prev_receipt = self.receiver.get_latest_capture()
                prev_id = prev_receipt.capture_id if prev_receipt else None
                log(
                    f"  [{len(captured_ids) + 1}/{self.config.max_conversations}] "
                    f"[{filter_name}] Triggering {self.config.hotkey} for '{row.title[:55]}'..."
                )
                self.input_backend.press_hotkey(self.config.hotkey)
                receipt = self._wait_for_new_capture(prev_id)
                thread_key = (
                    canonicalize_linkedin_thread_id(receipt.thread_id)
                    or receipt.thread_id
                    or receipt.filename
                )
                captured_ids.append(thread_key)
                known_thread_ids.add(thread_key)
                seen_fps_set.add(row_fp)
                self._save_checkpoint(
                    thread_key, receipt.title, row.title, seen_threads, seen_fps
                )
                log(
                    f"    Saved {receipt.filename} ({receipt.message_count} messages, thread={thread_key})"
                )

                if len(captured_ids) >= self.config.max_conversations:
                    stopped_reason = "max_conversations_reached"
                    break

                dwell = self.rng.uniform(self.config.min_delay_s, self.config.max_delay_s)
                log(f"    Waiting {dwell:.1f}s before next conversation...")
                self.sleep(dwell)

        self._deactivate_toggle_filters(active_toggles, log=log)
        return WalkSummary(
            captured_count=len(captured_ids),
            captured_thread_ids=tuple(captured_ids),
            stopped_reason=stopped_reason,
            filters_visited=tuple(filters_visited),
            skipped_count=skipped_count,
        )

    def run(self, *, log: Callable[[str], None] = print) -> WalkSummary:
        win_title = self.ui.focus_chrome_window()
        log(f"Attached to Chrome window: {win_title}")

        seen_threads, seen_fps, last_fp, fallback_title = self._load_checkpoint_state()
        seen_set = set(seen_threads)
        captured_ids: list[str] = []
        stopped_reason = "max_conversations_reached"

        if self.config.resume_from_checkpoint or self.config.resume_target:
            resume_stop = self._resume_to_checkpoint(
                last_fp=last_fp,
                seen_fps=seen_fps,
                fallback_title=fallback_title,
                log=log,
            )
            if resume_stop is not None:
                return WalkSummary(
                    captured_count=0,
                    captured_thread_ids=(),
                    stopped_reason=resume_stop,
                )

        for step_num in range(1, self.config.max_conversations + 1):
            before_snapshot = self.ui.inspect_messaging()
            if before_snapshot.safety_stop_reason:
                log(
                    f"Safety stop ({before_snapshot.safety_stop_reason}): "
                    f"{before_snapshot.safety_stop_detail or 'aborted'}"
                )
                stopped_reason = before_snapshot.safety_stop_reason
                break

            active_title = ""
            if before_snapshot.active_index is not None:
                active_title = before_snapshot.rows[before_snapshot.active_index].title

            prev_receipt = self.receiver.get_latest_capture()
            prev_id = prev_receipt.capture_id if prev_receipt else None

            log(
                f"[{step_num}/{self.config.max_conversations}] Triggering {self.config.hotkey} "
                f"for '{active_title or 'active thread'}'..."
            )
            self.input_backend.press_hotkey(self.config.hotkey)

            receipt = self._wait_for_new_capture(prev_id)
            thread_key = receipt.thread_id or receipt.filename

            if self.config.stop_on_seen and receipt.thread_id and receipt.thread_id in seen_set:
                log(
                    f"Reached already-checkpointed thread {receipt.thread_id} "
                    f"('{receipt.title or ''}'); stopping."
                )
                stopped_reason = "checkpoint_reached"
                break

            captured_ids.append(thread_key)
            seen_set.add(thread_key)
            self._save_checkpoint(thread_key, receipt.title, active_title, seen_threads, seen_fps)
            log(
                f"  Saved {receipt.filename} ({receipt.message_count} messages, thread={thread_key})"
            )

            if step_num >= self.config.max_conversations:
                break

            next_row = self._find_next_row(active_title)
            if next_row is None:
                log("No further conversation rows found; reached end of list.")
                stopped_reason = "end_of_list"
                break

            self._maybe_wander_mouse(next_row, log=log)

            tx, ty = pick_safe_target_point(next_row.rect, rng=self.rng)
            log(f"  Moving cursor to '{next_row.title}' at ({tx}, {ty})...")
            self.input_backend.move_mouse_human(tx, ty)
            self.input_backend.click_left()

            after_click = self._wait_for_active_change(active_title)
            if after_click is not None and after_click.safety_stop_reason:
                log(
                    f"Safety stop ({after_click.safety_stop_reason}): "
                    f"{after_click.safety_stop_detail or 'aborted'}"
                )
                stopped_reason = after_click.safety_stop_reason
                break
            dwell = self.rng.uniform(self.config.min_delay_s, self.config.max_delay_s)
            log(f"  Waiting {dwell:.1f}s before next capture...")
            self.sleep(dwell)

        return WalkSummary(
            captured_count=len(captured_ids),
            captured_thread_ids=tuple(captured_ids),
            stopped_reason=stopped_reason,
        )
