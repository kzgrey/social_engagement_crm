from __future__ import annotations

from dataclasses import dataclass
import random
import re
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
    resume_from_checkpoint: bool = False
    resume_target: str = ""
    max_resume_scrolls: int = 80
    resume_stagnant_limit: int = 8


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
                prev_fp = normalize_row_fingerprint(previous_active_title)
                for idx, row in enumerate(after.rows):
                    if (
                        row.title == previous_active_title
                        or _fingerprint_matches(normalize_row_fingerprint(row.title), prev_fp)
                    ) and idx + 1 < len(after.rows):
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

        # Keep bounded trailing history in checkpoint
        bounded_ids = seen_ids[-250:]
        bounded_fps = seen_fps[-250:]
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
