from __future__ import annotations

import unittest

from kass_collector_automation.checkpoint import InMemoryCheckpointStore
from kass_collector_automation.cli import main as collector_cli_main
from kass_collector_automation.linkedin_walker import (
    DEFAULT_MESSAGING_URL,
    LinkedInConversationWalker,
    WalkConfig,
)
from kass_collector_automation.mouse import ScreenRect
from kass_collector_automation.receiver_client import CaptureReceipt, KnownCaptures
from kass_collector_automation.windows_chrome_uia import ConversationRow, FilterControl, MessagingSnapshot


class _FakeInput:
    def __init__(self) -> None:
        self.events: list[tuple] = []
        self.cursor = (400, 400)

    def get_cursor_pos(self) -> tuple[int, int]:
        return self.cursor

    def get_screen_bounds(self) -> ScreenRect:
        return ScreenRect(0, 0, 1920, 1080)

    def move_mouse_human(self, x: int, y: int) -> None:
        self.cursor = (x, y)
        self.events.append(("move", x, y))

    def click_left(self) -> None:
        self.events.append(("click", self.cursor))

    def press_hotkey(self, hotkey: str) -> None:
        self.events.append(("hotkey", hotkey))

    def type_text(self, text: str) -> None:
        self.events.append(("type", text))

    def scroll_wheel(self, ticks: int) -> None:
        self.events.append(("scroll", ticks))


class _FakeReceiver:
    def __init__(self) -> None:
        self.latest: CaptureReceipt | None = None

    def get_latest_capture(self) -> CaptureReceipt | None:
        return self.latest

    def get_known_captures(self) -> KnownCaptures:
        return KnownCaptures()


class _SwitchingPageUIA:
    def __init__(self, snapshots: list[MessagingSnapshot]) -> None:
        self._snapshots = list(snapshots)
        self.idx = 0

    def focus_chrome_window(self) -> str:
        return "Notifications | LinkedIn - Google Chrome"

    def inspect_messaging(self) -> MessagingSnapshot:
        snap = self._snapshots[min(self.idx, len(self._snapshots) - 1)]
        self.idx += 1
        return snap


class MessagingAutoNavigateTests(unittest.TestCase):
    def test_sync_uncaptured_navigates_from_notifications_when_enabled(self) -> None:
        notif_snap = MessagingSnapshot(
            window_title="Notifications | LinkedIn",
            rows=(),
            active_index=None,
            list_rect=None,
            page_url="https://www.linkedin.com/notifications/",
            safety_stop_reason="navigated_away_from_messaging",
            safety_stop_detail="Browser navigated outside /messaging/.",
        )
        msg_row = ConversationRow(
            index=0,
            title="Jane Doe",
            is_active=True,
            rect=ScreenRect(100, 300, 400, 380),
            raw_name="Jane Doe. Active conversation",
        )
        focused = FilterControl(
            name="Focused",
            canonical_key="focused",
            rect=ScreenRect(100, 220, 180, 250),
            is_selected=True,
        )
        msg_snap = MessagingSnapshot(
            window_title="Messaging | LinkedIn",
            rows=(msg_row,),
            active_index=0,
            list_rect=ScreenRect(80, 280, 420, 900),
            page_url="https://www.linkedin.com/messaging/thread/abc/",
            filters=(focused,),
        )

        # 1. Without navigate_if_needed, starting on /notifications/ stops cleanly as before
        walker_off = LinkedInConversationWalker(
            ui=_SwitchingPageUIA([notif_snap]),
            input_backend=_FakeInput(),
            receiver=_FakeReceiver(),
            checkpoint_store=InMemoryCheckpointStore(),
            config=WalkConfig(navigate_if_needed=False),
            sleep_fn=lambda _s: None,
        )
        res_off = walker_off.reload_messaging(log=lambda _m: None)
        self.assertEqual(res_off.safety_stop_reason, "navigated_away_from_messaging")

        # 2. With navigate_if_needed=True, sends Ctrl+L -> DEFAULT_MESSAGING_URL -> Enter
        fake_in = _FakeInput()
        walker_on = LinkedInConversationWalker(
            ui=_SwitchingPageUIA([notif_snap, msg_snap]),
            input_backend=fake_in,
            receiver=_FakeReceiver(),
            checkpoint_store=InMemoryCheckpointStore(),
            config=WalkConfig(navigate_if_needed=True, reload_settle_min_s=0.0, reload_settle_max_s=0.0),
            sleep_fn=lambda _s: None,
        )
        res_on = walker_on.reload_messaging(log=lambda _m: None)
        self.assertIsNone(res_on.safety_stop_reason)
        self.assertEqual(len(res_on.rows), 1)
        self.assertIn(("hotkey", "ctrl+l"), fake_in.events)
        self.assertIn(("type", DEFAULT_MESSAGING_URL), fake_in.events)
        self.assertIn(("hotkey", "enter"), fake_in.events)

    def test_never_auto_navigates_away_from_security_checkpoint(self) -> None:
        checkpoint_snap = MessagingSnapshot(
            window_title="Security Verification | LinkedIn",
            rows=(),
            active_index=None,
            list_rect=None,
            page_url="https://www.linkedin.com/checkpoint/challenge/12345",
            safety_stop_reason="navigated_away_from_messaging",
            safety_stop_detail="Browser on checkpoint.",
        )
        fake_in = _FakeInput()
        walker = LinkedInConversationWalker(
            ui=_SwitchingPageUIA([checkpoint_snap]),
            input_backend=fake_in,
            receiver=_FakeReceiver(),
            checkpoint_store=InMemoryCheckpointStore(),
            config=WalkConfig(navigate_if_needed=True),
            sleep_fn=lambda _s: None,
        )
        res = walker.reload_messaging(log=lambda _m: None)
        self.assertEqual(res.safety_stop_reason, "navigated_away_from_messaging")
        self.assertEqual(fake_in.events, [])


if __name__ == "__main__":
    unittest.main()
