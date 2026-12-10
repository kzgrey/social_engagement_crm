from __future__ import annotations

from dataclasses import dataclass
import random
import time
from typing import Callable, Optional

from kass_canonical import SyncCheckpoint
from kass_collector_automation.checkpoint import CheckpointStore, InMemoryCheckpointStore
from kass_collector_automation.mouse import (
    InputBackend,
    ScreenRect,
    pick_random_screen_point,
    pick_safe_target_point,
)
from kass_collector_automation.receiver_client import CaptureReceipt, ReceiverClient
from kass_collector_automation.windows_chrome_uia import ConversationRow, MessagingSnapshot, MessagingUIBackend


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


@dataclass(frozen=True)
class WalkSummary:
    captured_count: int
    captured_thread_ids: tuple[str, ...]
    stopped_reason: str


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
        deadline = self.monotonic() + self.config.capture_timeout_s
        while self.monotonic() < deadline:
            latest = self.receiver.get_latest_capture()
            if latest is not None and latest.capture_id and latest.capture_id != previous_id:
                return latest
            self.sleep(0.25)
        raise TimeoutError(
            f"Timed out after {self.config.capture_timeout_s:.1f}s waiting for receiver capture confirmation."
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
                for idx, row in enumerate(after.rows):
                    if row.title == previous_active_title and idx + 1 < len(after.rows):
                        return after.rows[idx + 1]
        return None

    def _wait_for_active_change(self, previous_title: str) -> Optional[MessagingSnapshot]:
        deadline = self.monotonic() + self.config.transition_timeout_s
        while self.monotonic() < deadline:
            snap = self.ui.inspect_messaging()
            if snap.safety_stop_reason:
                return snap
            if snap.active_index is not None:
                active_row = snap.rows[snap.active_index]
                if active_row.title and active_row.title != previous_title:
                    return snap
            self.sleep(0.35)
        return None

    def _load_seen_threads(self) -> list[str]:
        existing = self.checkpoint_store.get(
            self.config.platform_connection_id, self.RESOURCE_TYPE, self.SCOPE_KEY
        )
        if existing and isinstance(existing.checkpoint_data.get("seen_thread_ids"), list):
            return [str(x) for x in existing.checkpoint_data["seen_thread_ids"]]
        return []

    def _save_checkpoint(self, thread_id: str, title: Optional[str], seen: list[str]) -> None:
        if thread_id not in seen:
            seen.append(thread_id)
        # Keep bounded trailing history in checkpoint
        bounded_seen = seen[-250:]
        self.checkpoint_store.save(
            SyncCheckpoint(
                platform_connection_id=self.config.platform_connection_id,
                resource_type=self.RESOURCE_TYPE,
                scope_key=self.SCOPE_KEY,
                checkpoint_data={
                    "last_thread_id": thread_id,
                    "last_title": title or "",
                    "seen_thread_ids": bounded_seen,
                },
            )
        )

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

    def run(self, *, log: Callable[[str], None] = print) -> WalkSummary:
        win_title = self.ui.focus_chrome_window()
        log(f"Attached to Chrome window: {win_title}")

        seen_threads = self._load_seen_threads()
        seen_set = set(seen_threads)
        captured_ids: list[str] = []
        stopped_reason = "max_conversations_reached"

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
            self._save_checkpoint(thread_key, receipt.title, seen_threads)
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
