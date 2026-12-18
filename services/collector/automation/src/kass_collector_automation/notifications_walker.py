from __future__ import annotations

from dataclasses import dataclass
import random
import re
import time
from typing import Callable, Optional, Protocol

from kass_canonical import SyncCheckpoint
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
    FilterControl,
    NotificationItem,
    NotificationSnapshot,
    PostExpansionSnapshot,
    classify_linkedin_page,
    extract_thread_id_from_url,
    is_linkedin_notifications_url,
    match_notification_filter_label,
)
from kass_contracts import extract_linkedin_activity_urn


DEFAULT_NOTIFICATIONS_URL = "https://www.linkedin.com/notifications/"


class NotificationUIBackend(Protocol):
    def focus_chrome_window(self) -> str: ...

    def inspect_notifications(self, *, require_linkedin_host: bool = True) -> NotificationSnapshot: ...

    def inspect_post_expansions(self) -> PostExpansionSnapshot: ...


_VOLATILE_NOTIF_PREFIX_RE = re.compile(
    r"^(?:unread notification[.,:\s]*|new notification[.,:\s]*)",
    re.IGNORECASE,
)
_VOLATILE_NOTIF_SUFFIX_RE = re.compile(
    r"(?:\bmark as (?:read|unread)\b|\bopen the options list\b|"
    r"\bnotification settings\b|\bmore options\b|\bturn off\b).*$",
    re.IGNORECASE,
)
_VOLATILE_NOTIF_TIME_RE = re.compile(
    r"\b(?:\d+\s*(?:s|sec|secs|second|seconds|m|min|mins|minute|minutes|"
    r"h|hr|hrs|hour|hours|d|day|days|w|wk|wks|week|weeks|mo|mos|month|months|yr|yrs|year|years)"
    r"(?:\s+ago)?|now|just now|today|yesterday)\b",
    re.IGNORECASE,
)


def normalize_notification_fingerprint(title: str) -> str:
    """Return a stable normalized key for a notification card across unread->read and time ticks."""
    cleaned = " ".join((title or "").split()).strip()
    cleaned = _VOLATILE_NOTIF_PREFIX_RE.sub("", cleaned).strip()
    cleaned = _VOLATILE_NOTIF_SUFFIX_RE.sub("", cleaned).strip()
    cleaned = _VOLATILE_NOTIF_TIME_RE.sub("", cleaned)
    cleaned = re.sub(r"[^a-z0-9]+", " ", cleaned.lower()).strip()
    return cleaned[:96]


@dataclass(frozen=True)
class NotificationWalkConfig:
    notifications_url: str = DEFAULT_NOTIFICATIONS_URL
    notification_filter: str = ""
    mentions_only: bool = False
    max_notifications: int = 10
    min_delay_s: float = 2.5
    max_delay_s: float = 5.5
    post_dwell_min_s: float = 1.5
    post_dwell_max_s: float = 3.5
    transition_timeout_s: float = 10.0
    expand_scroll_attempts: int = 0
    max_expand_clicks_per_page: int = 6
    max_scrolls: int = 25
    max_stagnant_scrolls: int = 3
    scroll_ticks_per_attempt: int = -4
    wander_probability: float = 0.20
    force_navigate: bool = False
    capture_enabled: bool = True
    capture_hotkey: str = "ctrl+shift+y"
    capture_timeout_s: float = 10.0
    skip_known: bool = True
    seen_streak_limit: int = 0
    project: Optional[str] = None


@dataclass(frozen=True)
class VisitedNotification:
    index: int
    title: str
    destination_url: Optional[str]
    destination_kind: str
    expansions_clicked: int
    capture_filename: Optional[str] = None
    capture_scope: Optional[str] = None


@dataclass(frozen=True)
class NotificationWalkSummary:
    visited_count: int
    expanded_count: int
    visited: tuple[VisitedNotification, ...] = ()
    stopped_reason: str = ""
    captured_count: int = 0
    list_captured_count: int = 0
    skipped_known_count: int = 0


class LinkedInNotificationWalker:
    """Drives Chrome purely via OS mouse & keyboard to open LinkedIn notifications, expand posts, capture, and return."""

    PLATFORM_CONNECTION_ID = "linkedin-browser"
    RESOURCE_TYPE = "notifications"
    SCOPE_KEY = "linkedin-notifications-feed"

    def __init__(
        self,
        *,
        ui: NotificationUIBackend,
        input_backend: InputBackend,
        receiver: ReceiverClient | None = None,
        checkpoint_store: CheckpointStore | None = None,
        config: NotificationWalkConfig | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        monotonic_fn: Callable[[], float] = time.monotonic,
        rng: random.Random | None = None,
    ) -> None:
        self.ui = ui
        self.input_backend = input_backend
        self.receiver = receiver
        self.checkpoint_store = checkpoint_store or InMemoryCheckpointStore()
        self.config = config or NotificationWalkConfig()
        self.sleep = sleep_fn
        self.monotonic = monotonic_fn
        self.rng = rng or random.Random()

    def _scope_key(self) -> str:
        flt = (self.config.notification_filter or "default").strip().lower() or "default"
        return f"{self.SCOPE_KEY}:{flt}"

    def _load_checkpoint_fps(self) -> list[str]:
        cp = self.checkpoint_store.get(
            self.PLATFORM_CONNECTION_ID,
            self.RESOURCE_TYPE,
            self._scope_key(),
        )
        if not cp or not isinstance(cp.checkpoint_data, dict):
            return []
        raw = cp.checkpoint_data.get("seen_notification_fps") or []
        return [str(fp) for fp in raw if isinstance(fp, str) and fp]

    def _save_checkpoint_fps(self, seen_fps: list[str], *, last_capture_id: Optional[str]) -> None:
        self.checkpoint_store.save(
            SyncCheckpoint(
                platform_connection_id=self.PLATFORM_CONNECTION_ID,
                resource_type=self.RESOURCE_TYPE,
                scope_key=self._scope_key(),
                checkpoint_data={
                    "seen_notification_fps": seen_fps[-1500:],
                    "last_capture_id": last_capture_id,
                },
            )
        )

    def _trigger_capture_and_wait(self, *, label: str, log: Callable[[str], None]) -> Optional[CaptureReceipt]:
        if self.receiver is None or not self.config.capture_enabled:
            return None
        prev_receipt = self.receiver.get_latest_capture()
        prev_id = prev_receipt.capture_id if prev_receipt is not None else None
        log(f"    Triggering {self.config.capture_hotkey} for {label}...")
        self.input_backend.press_hotkey(self.config.capture_hotkey)
        receipt = wait_for_new_capture(
            self.receiver,
            prev_id,
            timeout_s=self.config.capture_timeout_s,
            sleep_fn=self.sleep,
            monotonic_fn=self.monotonic,
        )
        log(
            f"    Saved {receipt.filename} (scope={receipt.capture_scope}, "
            f"msgs={receipt.message_count}, notifs={receipt.notification_count})"
        )
        return receipt

    def _inspect_notifications_resilient(
        self, *, require_linkedin_host: bool = True, retries: int = 3
    ) -> NotificationSnapshot:
        for attempt in range(retries):
            try:
                return self.ui.inspect_notifications(require_linkedin_host=require_linkedin_host)
            except Exception as exc:
                if "COMError" in type(exc).__name__ and attempt + 1 < retries:
                    self.sleep(0.25)
                    continue
                raise
        return self.ui.inspect_notifications(require_linkedin_host=require_linkedin_host)

    def _inspect_expansions_resilient(self, *, retries: int = 3) -> PostExpansionSnapshot:
        for attempt in range(retries):
            try:
                return self.ui.inspect_post_expansions()
            except Exception as exc:
                if "COMError" in type(exc).__name__ and attempt + 1 < retries:
                    self.sleep(0.25)
                    continue
                raise
        return self.ui.inspect_post_expansions()

    def _cursor_inside(self, rect: ScreenRect) -> bool:
        cx, cy = self.input_backend.get_cursor_pos()
        return rect.left <= cx <= rect.right and rect.top <= cy <= rect.bottom

    def _maybe_wander_mouse(self, *, log: Callable[[str], None]) -> None:
        prob = max(0.0, min(1.0, self.config.wander_probability))
        if prob <= 0.0 or self.rng.random() >= prob:
            return
        n_points = self.rng.randint(0, 3)
        if n_points == 0:
            return
        bounds = self.input_backend.get_screen_bounds()
        log(f"  Moving mouse across {n_points} random screen point(s)...")
        for _ in range(n_points):
            wx, wy = pick_random_screen_point(bounds, rng=self.rng)
            self.input_backend.move_mouse_human(wx, wy)
            self.sleep(self.rng.uniform(0.15, 0.65))

    def _navigate_via_omnibox(self, url: str, *, log: Callable[[str], None]) -> NotificationSnapshot:
        log(f"Navigating Chrome to {url} via Omnibox (ctrl+l)...")
        self.input_backend.press_hotkey("ctrl+l")
        self.sleep(self.rng.uniform(0.20, 0.45))
        self.input_backend.type_text(url)
        self.sleep(self.rng.uniform(0.15, 0.35))
        self.input_backend.press_hotkey("enter")

        deadline = self.monotonic() + self.config.transition_timeout_s
        last_snap = self._inspect_notifications_resilient(require_linkedin_host=False)
        while self.monotonic() < deadline:
            if last_snap.safety_stop_reason == "captcha_detected":
                return last_snap
            if is_linkedin_notifications_url(last_snap.page_url or "") and last_snap.items:
                self.sleep(self.rng.uniform(0.5, 1.0))
                return self._inspect_notifications_resilient(require_linkedin_host=True)
            self.sleep(0.45)
            last_snap = self._inspect_notifications_resilient(require_linkedin_host=False)
        return self._inspect_notifications_resilient(require_linkedin_host=True)

    def _ensure_on_notifications(self, *, log: Callable[[str], None]) -> NotificationSnapshot:
        snap = self._inspect_notifications_resilient(require_linkedin_host=False)
        if snap.safety_stop_reason == "captcha_detected":
            return snap
        if self.config.force_navigate or not is_linkedin_notifications_url(snap.page_url or ""):
            return self._navigate_via_omnibox(self.config.notifications_url, log=log)
        return self._inspect_notifications_resilient(require_linkedin_host=True)

    def _apply_filter_if_requested(
        self, snap: NotificationSnapshot, *, log: Callable[[str], None]
    ) -> NotificationSnapshot:
        raw_filter = self.config.notification_filter.strip()
        if not raw_filter or snap.safety_stop_reason:
            return snap
        target_key = match_notification_filter_label(raw_filter) or raw_filter.lower()
        pill: Optional[FilterControl] = next(
            (f for f in snap.filters if f.canonical_key == target_key or f.name.lower() == target_key),
            None,
        )
        if pill is None or pill.is_selected:
            return snap

        tx, ty = pick_safe_target_point(pill.rect, rng=self.rng)
        log(f"Selecting notification filter '{pill.name}' at ({tx}, {ty})...")
        self.input_backend.move_mouse_human(tx, ty)
        self.input_backend.click_left()
        self.sleep(self.rng.uniform(1.1, 1.8))
        return self._inspect_notifications_resilient(require_linkedin_host=True)

    def _wait_for_navigation_off_notifications(self) -> Optional[PostExpansionSnapshot]:
        deadline = self.monotonic() + self.config.transition_timeout_s
        while self.monotonic() < deadline:
            snap = self._inspect_expansions_resilient()
            if snap.safety_stop_reason:
                return snap
            if snap.page_url and not is_linkedin_notifications_url(snap.page_url):
                # Allow LinkedIn's SPA time to hydrate the highlighted post/comments DOM
                self.sleep(self.rng.uniform(1.4, 2.1))
                return self._inspect_expansions_resilient()
            self.sleep(0.35)
        return None

    def _expand_post_contents(self, *, log: Callable[[str], None]) -> tuple[int, Optional[str], Optional[str]]:
        """Click visible 'see more' / '…more' controls on the destination page using OS mouse input."""
        clicked_positions: list[tuple[str, int]] = []
        total_clicked = 0
        scrolls_used = 0

        while total_clicked < self.config.max_expand_clicks_per_page:
            snap = self._inspect_expansions_resilient()
            if snap.safety_stop_reason:
                return total_clicked, snap.safety_stop_reason, snap.safety_stop_detail

            unclicked = [
                btn
                for btn in snap.expand_buttons
                if not any(
                    prev_name == btn.name and abs(prev_y - btn.rect.center[1]) <= 14
                    for prev_name, prev_y in clicked_positions
                )
            ]
            if unclicked:
                btn = unclicked[0]
                clicked_positions.append((btn.name, btn.rect.center[1]))
                tx, ty = pick_safe_target_point(btn.rect, rng=self.rng)
                log(f"    Expanding post control '{btn.name}' at ({tx}, {ty})...")
                self.input_backend.move_mouse_human(tx, ty)
                self.input_backend.click_left()
                total_clicked += 1
                self.sleep(self.rng.uniform(0.55, 1.05))
                continue

            if scrolls_used >= self.config.expand_scroll_attempts:
                break
            if snap.content_rect is not None and not self._cursor_inside(snap.content_rect):
                sx, sy = pick_safe_target_point(snap.content_rect, rng=self.rng)
                self.input_backend.move_mouse_human(sx, sy)
            self.input_backend.scroll_wheel(self.config.scroll_ticks_per_attempt)
            scrolls_used += 1
            self.sleep(self.rng.uniform(0.65, 1.15))

        return total_clicked, None, None

    def _navigate_back_to_notifications(self, *, log: Callable[[str], None]) -> NotificationSnapshot:
        """Use native Browser Back (alt+left), falling back to Omnibox navigation if needed."""
        for attempt in range(2):
            log("  Navigating back to Notifications (alt+left)...")
            self.input_backend.press_hotkey("alt+left")
            deadline = self.monotonic() + min(self.config.transition_timeout_s, 6.0)
            while self.monotonic() < deadline:
                self.sleep(0.40)
                snap = self._inspect_notifications_resilient(require_linkedin_host=False)
                if snap.safety_stop_reason == "captcha_detected":
                    return snap
                if is_linkedin_notifications_url(snap.page_url or ""):
                    if snap.items:
                        self.sleep(self.rng.uniform(0.35, 0.70))
                        return self._inspect_notifications_resilient(require_linkedin_host=True)
            snap_after = self._inspect_notifications_resilient(require_linkedin_host=False)
            if is_linkedin_notifications_url(snap_after.page_url or ""):
                return self._inspect_notifications_resilient(require_linkedin_host=True)
            if attempt == 0:
                log("  Browser did not land on /notifications yet; retrying alt+left...")

        log("  Browser Back did not restore /notifications; returning via Omnibox...")
        return self._navigate_via_omnibox(self.config.notifications_url, log=log)

    def run(self, *, log: Callable[[str], None] = print) -> NotificationWalkSummary:
        win_title = self.ui.focus_chrome_window()
        log(f"Attached to Chrome window: {win_title}")

        snap = self._ensure_on_notifications(log=log)
        if snap.safety_stop_reason:
            log(f"Safety stop ({snap.safety_stop_reason}): {snap.safety_stop_detail or 'aborted'}")
            return NotificationWalkSummary(0, 0, stopped_reason=snap.safety_stop_reason)

        snap = self._apply_filter_if_requested(snap, log=log)
        if snap.safety_stop_reason:
            log(f"Safety stop ({snap.safety_stop_reason}): {snap.safety_stop_detail or 'aborted'}")
            return NotificationWalkSummary(0, 0, stopped_reason=snap.safety_stop_reason)

        known = KnownCaptures(thread_ids=frozenset(), titles=frozenset())
        if self.receiver is not None and self.config.skip_known:
            try:
                known = self.receiver.get_known_captures(project=self.config.project)
            except Exception:
                pass
        known_activity_urns = set(known.activity_urns)
        known_thread_ids = set(known.thread_ids)

        checkpoint_fps = self._load_checkpoint_fps() if self.config.skip_known else []
        checkpoint_fp_set = set(checkpoint_fps)
        seen_fps: set[str] = set()
        captured_list_sigs: set[tuple[str, ...]] = set()
        visited_records: list[VisitedNotification] = []
        total_expanded = 0
        captured_count = 0
        list_captured_count = 0
        skipped_known_count = 0
        known_streak = 0
        last_capture_id: Optional[str] = None
        scroll_count = 0
        stagnant_scrolls = 0
        last_tail_sig: tuple[str, ...] = ()
        stopped_reason = "max_notifications_reached"

        while len(visited_records) < self.config.max_notifications:
            if not is_linkedin_notifications_url(snap.page_url or ""):
                snap = self._navigate_via_omnibox(self.config.notifications_url, log=log)
                if snap.safety_stop_reason:
                    stopped_reason = snap.safety_stop_reason
                    break
                snap = self._apply_filter_if_requested(snap, log=log)

            if snap.safety_stop_reason:
                log(f"Safety stop ({snap.safety_stop_reason}): {snap.safety_stop_detail or 'aborted'}")
                stopped_reason = snap.safety_stop_reason
                break

            if not snap.items:
                stopped_reason = "no_notifications_visible"
                log("No notification items visible in current view; stopping.")
                break

            item_fps = [normalize_notification_fingerprint(item.title) for item in snap.items]
            list_sig = tuple(fp for fp in item_fps if fp)
            if (
                list_sig
                and list_sig not in captured_list_sigs
                and self.receiver is not None
                and self.config.capture_enabled
            ):
                list_receipt = self._trigger_capture_and_wait(
                    label=f"notifications list ({len(snap.items)} item(s))",
                    log=log,
                )
                captured_list_sigs.add(list_sig)
                if list_receipt is not None:
                    list_captured_count += 1
                    captured_count += 1
                    last_capture_id = list_receipt.capture_id

            next_pair: Optional[tuple[NotificationItem, str]] = None
            stopped_on_streak = False
            for item, fp in zip(snap.items, item_fps):
                if not fp or fp in seen_fps:
                    continue
                if self.config.mentions_only and not item.is_mention_hint:
                    seen_fps.add(fp)
                    continue
                if self.config.skip_known and fp in checkpoint_fp_set:
                    seen_fps.add(fp)
                    skipped_known_count += 1
                    known_streak += 1
                    log(f"  [skip] Previously captured notification '{item.title[:58]}'")
                    if self.config.seen_streak_limit > 0 and known_streak >= self.config.seen_streak_limit:
                        stopped_on_streak = True
                        stopped_reason = "seen_streak_limit"
                        log(
                            f"Stopping notifications walk after {known_streak} consecutive known notifications."
                        )
                        break
                    continue
                next_pair = (item, fp)
                break

            if stopped_on_streak:
                break

            if next_pair is None:
                sig = tuple(item_fps[-3:])
                if sig == last_tail_sig:
                    stagnant_scrolls += 1
                else:
                    stagnant_scrolls = 0
                    last_tail_sig = sig

                if (
                    stagnant_scrolls >= self.config.max_stagnant_scrolls
                    or scroll_count >= self.config.max_scrolls
                    or snap.list_rect is None
                ):
                    stopped_reason = "end_of_notifications"
                    log("Reached end of visible notifications.")
                    break

                if not self._cursor_inside(snap.list_rect):
                    sx, sy = pick_safe_target_point(snap.list_rect, rng=self.rng)
                    self.input_backend.move_mouse_human(sx, sy)
                self.input_backend.scroll_wheel(self.config.scroll_ticks_per_attempt)
                scroll_count += 1
                self.sleep(self.rng.uniform(0.85, 1.45))
                snap = self._inspect_notifications_resilient(require_linkedin_host=True)
                continue

            stagnant_scrolls = 0
            item, fp = next_pair
            seen_fps.add(fp)

            self._maybe_wander_mouse(log=log)
            tx, ty = pick_safe_target_point(item.target_rect, rng=self.rng)
            step_num = len(visited_records) + 1
            log(
                f"[{step_num}/{self.config.max_notifications}] Clicking notification "
                f"'{item.title[:68]}' at ({tx}, {ty})..."
            )
            self.input_backend.move_mouse_human(tx, ty)
            self.input_backend.click_left()

            dest_snap = self._wait_for_navigation_off_notifications()
            if dest_snap is None:
                log("  Click did not navigate away from /notifications; moving to next item.")
                snap = self._inspect_notifications_resilient(require_linkedin_host=True)
                continue

            if dest_snap.safety_stop_reason:
                log(
                    f"Safety stop ({dest_snap.safety_stop_reason}): "
                    f"{dest_snap.safety_stop_detail or 'aborted'}"
                )
                stopped_reason = dest_snap.safety_stop_reason
                break

            dest_url = dest_snap.page_url
            dest_kind = dest_snap.page_kind or classify_linkedin_page(dest_url)
            log(f"  Opened destination ({dest_kind}): {dest_url or '<unknown URL>'}")

            dest_activity_urn = extract_linkedin_activity_urn(dest_url)
            dest_thread_id = extract_thread_id_from_url(dest_url)
            already_known_dest = bool(
                self.config.skip_known
                and (
                    (dest_activity_urn and dest_activity_urn in known_activity_urns)
                    or (dest_thread_id and dest_thread_id in known_thread_ids)
                )
            )

            expansions_clicked = 0
            dest_receipt: Optional[CaptureReceipt] = None
            if already_known_dest:
                known_streak += 1
                skipped_known_count += 1
                log(
                    f"    [skip] Destination already captured "
                    f"({dest_activity_urn or dest_thread_id}); skipping capture."
                )
            else:
                known_streak = 0
                if dest_kind in {"post", "other"}:
                    expansions_clicked, expand_stop, expand_detail = self._expand_post_contents(log=log)
                    total_expanded += expansions_clicked
                    if expand_stop:
                        log(f"Safety stop ({expand_stop}): {expand_detail or 'aborted'}")
                        stopped_reason = expand_stop
                        break
                    if expansions_clicked == 0 and dest_kind == "post":
                        log("    Post already fully expanded (no 'see more'/'…more' controls visible).")

                if self.receiver is not None and self.config.capture_enabled:
                    dest_receipt = self._trigger_capture_and_wait(
                        label=f"destination {dest_kind} ({item.title[:36]})",
                        log=log,
                    )
                    if dest_receipt is not None:
                        captured_count += 1
                        last_capture_id = dest_receipt.capture_id
                        if dest_receipt.activity_urn:
                            known_activity_urns.add(dest_receipt.activity_urn)
                        if dest_receipt.thread_id:
                            known_thread_ids.add(dest_receipt.thread_id)
                if dest_activity_urn:
                    known_activity_urns.add(dest_activity_urn)
                if dest_thread_id:
                    known_thread_ids.add(dest_thread_id)

            if (already_known_dest or dest_receipt is not None) and fp not in checkpoint_fp_set:
                checkpoint_fp_set.add(fp)
                checkpoint_fps.append(fp)
                self._save_checkpoint_fps(checkpoint_fps, last_capture_id=last_capture_id)

            if not already_known_dest:
                visited_records.append(
                    VisitedNotification(
                        index=len(visited_records) + 1,
                        title=item.title,
                        destination_url=dest_url,
                        destination_kind=dest_kind,
                        expansions_clicked=expansions_clicked,
                        capture_filename=dest_receipt.filename if dest_receipt else None,
                        capture_scope=dest_receipt.capture_scope if dest_receipt else None,
                    )
                )
                post_dwell = self.rng.uniform(self.config.post_dwell_min_s, self.config.post_dwell_max_s)
                if post_dwell > 0:
                    self.sleep(post_dwell)

            snap = self._navigate_back_to_notifications(log=log)
            if snap.safety_stop_reason:
                log(f"Safety stop ({snap.safety_stop_reason}): {snap.safety_stop_detail or 'aborted'}")
                stopped_reason = snap.safety_stop_reason
                break
            snap = self._apply_filter_if_requested(snap, log=log)

            if already_known_dest:
                if self.config.seen_streak_limit > 0 and known_streak >= self.config.seen_streak_limit:
                    stopped_reason = "seen_streak_limit"
                    log(
                        f"Stopping notifications walk after {known_streak} consecutive known notifications."
                    )
                    break
                continue

            if len(visited_records) >= self.config.max_notifications:
                stopped_reason = "max_notifications_reached"
                break

            dwell = self.rng.uniform(self.config.min_delay_s, self.config.max_delay_s)
            if dwell > 0:
                log(f"  Waiting {dwell:.1f}s before next notification...")
                self.sleep(dwell)

        return NotificationWalkSummary(
            visited_count=len(visited_records),
            expanded_count=total_expanded,
            captured_count=captured_count,
            list_captured_count=list_captured_count,
            skipped_known_count=skipped_known_count,
            visited=tuple(visited_records),
            stopped_reason=stopped_reason,
        )
