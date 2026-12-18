from __future__ import annotations

from pathlib import Path
import random
import tempfile
import unittest

from kass_canonical import SyncCheckpoint
from kass_collector_automation.checkpoint import (
    InMemoryCheckpointStore,
    JsonFileCheckpointStore,
    emit_with_checkpoint,
)
from kass_collector_automation.linkedin_walker import (
    LinkedInConversationWalker,
    WalkConfig,
    normalize_row_fingerprint,
)
from kass_collector_automation.mouse import (
    FailsafeAbortError,
    ScreenRect,
    generate_human_path,
    parse_hotkey,
    pick_random_screen_point,
    pick_safe_target_point,
)
from kass_collector_automation.notifications_walker import (
    LinkedInNotificationWalker,
    NotificationWalkConfig,
    normalize_notification_fingerprint,
)
from kass_collector_automation.receiver_client import CaptureReceipt, KnownCaptures
from kass_collector_automation.windows_chrome_uia import (
    ConversationRow,
    ExpandButton,
    FilterControl,
    MessagingSnapshot,
    NotificationItem,
    NotificationSnapshot,
    PostExpansionSnapshot,
    WindowsChromeMessagingUIA,
    classify_linkedin_page,
    clean_conversation_row_title,
    extract_thread_id_from_url,
    is_linkedin_messaging_url,
    is_linkedin_notifications_url,
    match_filter_label,
)
from kass_contracts import RawCapture


class _FakeUI:
    def __init__(self, snapshots: list[MessagingSnapshot]) -> None:
        self._snapshots = list(snapshots)
        self._last = snapshots[-1]

    def focus_chrome_window(self) -> str:
        return "Messaging | LinkedIn - Google Chrome"

    def inspect_messaging(self) -> MessagingSnapshot:
        if self._snapshots:
            self._last = self._snapshots.pop(0)
        return self._last


class _FakeInput:
    def __init__(self, *, on_scroll=None, fail_on_move: bool = False) -> None:
        self.cursor = (200, 200)
        self.moves: list[tuple[int, int]] = []
        self.clicks: list[tuple[int, int]] = []
        self.scrolls: list[int] = []
        self.hotkeys: list[str] = []
        self.typed: list[str] = []
        self._on_scroll = on_scroll
        self._fail_on_move = fail_on_move

    def get_cursor_pos(self) -> tuple[int, int]:
        return self.cursor

    def get_screen_bounds(self) -> ScreenRect:
        return ScreenRect(left=0, top=0, right=1920, bottom=1080)

    def move_mouse_human(self, target_x: int, target_y: int) -> None:
        if self._fail_on_move:
            raise FailsafeAbortError("Failsafe corner reached")
        self.cursor = (target_x, target_y)
        self.moves.append((target_x, target_y))

    def click_left(self, hold_min_s: float = 0.055, hold_max_s: float = 0.125) -> None:
        self.clicks.append(self.cursor)

    def scroll_wheel(self, ticks: int) -> None:
        self.scrolls.append(ticks)
        if self._on_scroll:
            self._on_scroll(ticks)

    def press_hotkey(self, hotkey: str) -> None:
        self.hotkeys.append(hotkey)

    def type_text(self, text: str) -> None:
        self.typed.append(text)


class _FakeReceiver:
    def __init__(self, receipts: list[CaptureReceipt]) -> None:
        self._receipts = list(receipts)
        self._current: CaptureReceipt | None = None
        self._hotkey_step = 0

    def trigger_next(self) -> None:
        if self._hotkey_step < len(self._receipts):
            self._current = self._receipts[self._hotkey_step]
            self._hotkey_step += 1

    def get_latest_capture(self) -> CaptureReceipt | None:
        return self._current


class CollectorAutomationTestCase(unittest.TestCase):
    def test_checkpoint_advances_only_after_durable_ack(self) -> None:
        store = InMemoryCheckpointStore()
        capture = RawCapture(
            platform_id="linkedin",
            platform_connection_id="conn-zack",
            resource_type="conversation",
            payload_format="dom-html",
            payload_version="1.0",
            payload={"html": "<html></html>"},
        )
        checkpoint = SyncCheckpoint(
            platform_connection_id="conn-zack",
            resource_type="conversation",
            scope_key="inbox",
            checkpoint_data={"cursor": "msg-100"},
        )

        # Rejected delivery must NOT advance checkpoint
        self.assertFalse(
            emit_with_checkpoint(capture, checkpoint, lambda _: False, store)
        )
        self.assertIsNone(store.get("conn-zack", "conversation", "inbox"))

        # Accepted delivery advances checkpoint
        self.assertTrue(
            emit_with_checkpoint(capture, checkpoint, lambda _: True, store)
        )
        saved = store.get("conn-zack", "conversation", "inbox")
        self.assertIsNotNone(saved)
        assert saved is not None
        self.assertEqual(saved.checkpoint_data["cursor"], "msg-100")

    def test_json_file_checkpoint_store_persists_across_reloads(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            ckpt_path = Path(tmpdir) / "checkpoints.json"
            store1 = JsonFileCheckpointStore(ckpt_path)
            store1.save(
                SyncCheckpoint(
                    platform_connection_id="linkedin-chrome-default",
                    resource_type="conversation",
                    scope_key="linkedin-messaging-inbox",
                    checkpoint_data={"last_thread_id": "thread-42", "seen_thread_ids": ["thread-42"]},
                )
            )

            store2 = JsonFileCheckpointStore(ckpt_path)
            loaded = store2.get(
                "linkedin-chrome-default", "conversation", "linkedin-messaging-inbox"
            )
            self.assertIsNotNone(loaded)
            assert loaded is not None
            self.assertEqual(loaded.checkpoint_data["last_thread_id"], "thread-42")
            self.assertEqual(loaded.checkpoint_data["seen_thread_ids"], ["thread-42"])

    def test_pick_safe_target_point_avoids_checkbox_and_menu_edges(self) -> None:
        rect = ScreenRect(left=100, top=200, right=400, bottom=280)
        rng = random.Random(123)
        for _ in range(25):
            x, y = pick_safe_target_point(rect, rng=rng)
            self.assertGreaterEqual(x, 190)
            self.assertLessEqual(x, 316)
            self.assertGreaterEqual(y, 222)
            self.assertLessEqual(y, 258)

    def test_generate_human_path_has_curved_steps_and_exact_endpoint(self) -> None:
        rng = random.Random(7)
        path = generate_human_path((100, 120), (620, 480), rng=rng)
        self.assertGreaterEqual(len(path), 14)
        self.assertEqual((path[-1].x, path[-1].y), (620, 480))
        self.assertTrue(all(step.delay_s >= 0.004 for step in path))

    def test_parse_hotkey_variants_and_validation(self) -> None:
        mods, key = parse_hotkey("ctrl+shift+y")
        self.assertEqual(mods, [0x11, 0x10])
        self.assertEqual(key, ord("Y"))
        with self.assertRaises(ValueError):
            parse_hotkey("")
        with self.assertRaises(ValueError):
            parse_hotkey("ctrl+notakey")

    def test_clean_conversation_row_title_strips_linkedin_markers(self) -> None:
        raw = (
            "Peter Yim May 21 You: Sounds good . Active conversation "
            ". Press return to go to conversation details"
        )
        self.assertEqual(clean_conversation_row_title(raw), "Peter Yim May 21 You: Sounds good")

    def test_walker_captures_advances_scrolls_and_checkpoints(self) -> None:
        list_rect = ScreenRect(left=120, top=180, right=420, bottom=620)
        row0 = ConversationRow(0, "Alice", True, ScreenRect(120, 200, 420, 290), "Alice . Active conversation")
        row1 = ConversationRow(1, "Bob", False, ScreenRect(120, 295, 420, 385), "Bob")
        row1_active = ConversationRow(0, "Bob", True, ScreenRect(120, 295, 420, 385), "Bob . Active conversation")
        row2 = ConversationRow(1, "Carol", False, ScreenRect(120, 390, 420, 480), "Carol")
        row2_active = ConversationRow(1, "Carol", True, ScreenRect(120, 390, 420, 480), "Carol . Active conversation")

        # Initial snapshot -> after row 1 click (at bottom) -> after scroll reveals row2 -> after row 2 click -> final check
        snapshots = [
            MessagingSnapshot("Messaging | LinkedIn", (row0, row1), active_index=0, list_rect=list_rect),
            MessagingSnapshot("Messaging | LinkedIn", (row0, row1), active_index=0, list_rect=list_rect),
            # Before step 2 capture (after clicking row1, wait_for_active_change + next step inspect)
            MessagingSnapshot("Messaging | LinkedIn", (row1_active,), active_index=0, list_rect=list_rect),
            MessagingSnapshot("Messaging | LinkedIn", (row1_active,), active_index=0, list_rect=list_rect),
            # During _find_next_row: first inspect sees only row1_active, scroll reveals row2
            MessagingSnapshot("Messaging | LinkedIn", (row1_active,), active_index=0, list_rect=list_rect),
            MessagingSnapshot("Messaging | LinkedIn", (row1_active, row2), active_index=0, list_rect=list_rect),
            # After clicking row2
            MessagingSnapshot("Messaging | LinkedIn", (row1, row2_active), active_index=1, list_rect=list_rect),
            MessagingSnapshot("Messaging | LinkedIn", (row1, row2_active), active_index=1, list_rect=list_rect),
        ]
        ui = _FakeUI(snapshots)

        receipts = [
            CaptureReceipt("cap-1", "0001.html", "/tmp/0001.html", "linkedin-conversation", "thread-1", "Alice", 2, "t1"),
            CaptureReceipt("cap-2", "0002.html", "/tmp/0002.html", "linkedin-conversation", "thread-2", "Bob", 3, "t2"),
            CaptureReceipt("cap-3", "0003.html", "/tmp/0003.html", "linkedin-conversation", "thread-3", "Carol", 1, "t3"),
        ]
        receiver = _FakeReceiver(receipts)

        class _HookedInput(_FakeInput):
            def press_hotkey(self, hotkey: str) -> None:
                super().press_hotkey(hotkey)
                receiver.trigger_next()

        inp = _HookedInput()
        store = InMemoryCheckpointStore()
        clock = [0.0]

        def advance_sleep(dt: float) -> None:
            clock[0] += max(dt, 0.01)

        walker = LinkedInConversationWalker(
            ui=ui,
            input_backend=inp,
            receiver=receiver,
            checkpoint_store=store,
            config=WalkConfig(
                max_conversations=3,
                min_delay_s=0.1,
                max_delay_s=0.2,
                wander_probability=0.0,
            ),
            sleep_fn=advance_sleep,
            monotonic_fn=lambda: clock[0],
            rng=random.Random(99),
        )
        summary = walker.run(log=lambda _: None)

        self.assertEqual(summary.captured_count, 3)
        self.assertEqual(summary.captured_thread_ids, ("thread-1", "thread-2", "thread-3"))
        self.assertEqual(summary.stopped_reason, "max_conversations_reached")
        self.assertEqual(inp.hotkeys, ["ctrl+shift+y", "ctrl+shift+y", "ctrl+shift+y"])
        self.assertEqual(len(inp.clicks), 2)
        self.assertEqual(inp.scrolls, [-4])

        saved = store.get(
            "linkedin-chrome-default",
            LinkedInConversationWalker.RESOURCE_TYPE,
            LinkedInConversationWalker.SCOPE_KEY,
        )
        self.assertIsNotNone(saved)
        assert saved is not None
        self.assertEqual(saved.checkpoint_data["last_thread_id"], "thread-3")
        self.assertEqual(saved.checkpoint_data["seen_thread_ids"], ["thread-1", "thread-2", "thread-3"])

    def test_walker_stops_on_seen_checkpoint(self) -> None:
        row0 = ConversationRow(0, "Alice", True, ScreenRect(100, 200, 400, 280), "Alice")
        ui = _FakeUI([MessagingSnapshot("Messaging | LinkedIn", (row0,), active_index=0, list_rect=None)])
        receiver = _FakeReceiver(
            [CaptureReceipt("cap-1", "0001.html", "/tmp/0001.html", "linkedin-conversation", "thread-1", "Alice", 2, "t1")]
        )

        class _HookedInput(_FakeInput):
            def press_hotkey(self, hotkey: str) -> None:
                super().press_hotkey(hotkey)
                receiver.trigger_next()

        inp = _HookedInput()
        store = InMemoryCheckpointStore()
        store.save(
            SyncCheckpoint(
                platform_connection_id="linkedin-chrome-default",
                resource_type=LinkedInConversationWalker.RESOURCE_TYPE,
                scope_key=LinkedInConversationWalker.SCOPE_KEY,
                checkpoint_data={"seen_thread_ids": ["thread-1"]},
            )
        )

        walker = LinkedInConversationWalker(
            ui=ui,
            input_backend=inp,
            receiver=receiver,
            checkpoint_store=store,
            config=WalkConfig(max_conversations=5, stop_on_seen=True, min_delay_s=0.0, max_delay_s=0.0),
            sleep_fn=lambda _: None,
            rng=random.Random(1),
        )
        summary = walker.run(log=lambda _: None)
        self.assertEqual(summary.stopped_reason, "checkpoint_reached")
        self.assertEqual(summary.captured_count, 0)
        self.assertEqual(inp.clicks, [])

    def test_walker_propagates_failsafe_abort(self) -> None:
        row0 = ConversationRow(0, "Alice", True, ScreenRect(100, 200, 400, 280), "Alice")
        row1 = ConversationRow(1, "Bob", False, ScreenRect(100, 290, 400, 370), "Bob")
        ui = _FakeUI([MessagingSnapshot("Messaging | LinkedIn", (row0, row1), active_index=0, list_rect=None)])
        receiver = _FakeReceiver(
            [CaptureReceipt("cap-1", "0001.html", "/tmp/0001.html", "linkedin-conversation", "thread-1", "Alice", 2, "t1")]
        )

        class _AbortInput(_FakeInput):
            def press_hotkey(self, hotkey: str) -> None:
                super().press_hotkey(hotkey)
                receiver.trigger_next()

        inp = _AbortInput(fail_on_move=True)
        walker = LinkedInConversationWalker(
            ui=ui,
            input_backend=inp,
            receiver=receiver,
            config=WalkConfig(max_conversations=2, min_delay_s=0.0, max_delay_s=0.0),
            sleep_fn=lambda _: None,
            rng=random.Random(1),
        )
        with self.assertRaises(FailsafeAbortError):
            walker.run(log=lambda _: None)

    def test_windows_chrome_uia_inspects_document_tree_without_walktree(self) -> None:
        class _Rect:
            def __init__(self, left: int, top: int, right: int, bottom: int) -> None:
                self.left = left
                self.top = top
                self.right = right
                self.bottom = bottom

        class _Node:
            def __init__(
                self,
                *,
                class_name: str = "Pane",
                name: str = "",
                control_type: str = "PaneControl",
                rect: _Rect | None = None,
                is_offscreen: bool = False,
                children: list[_Node] | None = None,
            ) -> None:
                self.ClassName = class_name
                self.Name = name
                self.ControlTypeName = control_type
                self.BoundingRectangle = rect
                self.IsOffscreen = is_offscreen
                self._children = list(children or [])
                self._parent: _Node | None = None
                for ch in self._children:
                    ch._parent = self

            def GetChildren(self) -> list[_Node]:
                return list(self._children)

            def GetParentControl(self) -> _Node | None:
                return self._parent

            def SetActive(self) -> None:
                pass

            def SetFocus(self) -> None:
                pass

        # Matches real Chrome UIA layout: ListControl("Conversation List") -> ListItemControl -> 1x1 visually-hidden spans
        row_active = _Node(
            control_type="ListItemControl",
            rect=_Rect(100, 200, 420, 280),
            children=[
                _Node(name="Alice", control_type="TextControl", rect=_Rect(150, 210, 250, 230)),
                _Node(name=". Active conversation", control_type="TextControl", rect=_Rect(150, 230, 151, 231)),
                _Node(
                    name=". Press return to go to conversation details",
                    control_type="TextControl",
                    rect=_Rect(150, 231, 151, 232),
                ),
            ],
        )
        row_next = _Node(
            control_type="ListItemControl",
            rect=_Rect(100, 285, 420, 365),
            children=[
                _Node(name="Bob", control_type="TextControl", rect=_Rect(150, 295, 250, 315)),
                _Node(
                    name=". Press return to go to conversation details",
                    control_type="TextControl",
                    rect=_Rect(150, 315, 151, 316),
                ),
            ],
        )
        row_empty_spacer = _Node(control_type="ListItemControl", rect=_Rect(100, 195, 420, 196))
        row_offscreen = _Node(
            control_type="ListItemControl",
            rect=_Rect(100, 900, 420, 980),
            is_offscreen=True,
            children=[_Node(name="Offscreen", control_type="TextControl", rect=_Rect(150, 910, 250, 930))],
        )
        conv_list = _Node(
            name="Conversation List",
            control_type="ListControl",
            children=[row_empty_spacer, row_next, row_active, row_offscreen],
        )
        doc = _Node(
            name="Messaging | LinkedIn",
            control_type="DocumentControl",
            rect=_Rect(0, 80, 1400, 900),
            children=[_Node(control_type="DocumentControl", children=[conv_list])],
        )
        chrome_linkedin = _Node(
            class_name="Chrome_WidgetWin_1",
            name="Messaging | LinkedIn - Google Chrome",
            children=[_Node(children=[doc])],
        )
        chrome_devtools = _Node(
            class_name="Chrome_WidgetWin_1",
            name="DevTools - LinkedIn - Google Chrome",
            children=[],
        )
        chrome_other = _Node(
            class_name="Chrome_WidgetWin_1",
            name="New Tab - Google Chrome",
            children=[],
        )
        desktop = _Node(children=[chrome_devtools, chrome_other, chrome_linkedin])

        class _FakeAuto:
            def GetRootControl(self) -> _Node:
                return desktop

        uia = WindowsChromeMessagingUIA(_auto=_FakeAuto())
        self.assertEqual(uia.focus_chrome_window(), "Messaging | LinkedIn - Google Chrome")
        snap = uia.inspect_messaging()
        self.assertEqual(snap.window_title, "Messaging | LinkedIn - Google Chrome")
        self.assertEqual([r.title for r in snap.rows], ["Alice", "Bob"])
        self.assertEqual(snap.active_index, 0)
        self.assertEqual(snap.list_rect, ScreenRect(100, 200, 420, 365))

    def test_windows_chrome_uia_marker_parent_fallback_for_tiny_spans(self) -> None:
        class _Rect:
            def __init__(self, left: int, top: int, right: int, bottom: int) -> None:
                self.left = left
                self.top = top
                self.right = right
                self.bottom = bottom

        class _Node:
            def __init__(
                self,
                *,
                class_name: str = "Pane",
                name: str = "",
                control_type: str = "PaneControl",
                rect: _Rect | None = None,
                children: list[_Node] | None = None,
            ) -> None:
                self.ClassName = class_name
                self.Name = name
                self.ControlTypeName = control_type
                self.BoundingRectangle = rect
                self.IsOffscreen = False
                self._children = list(children or [])
                for ch in self._children:
                    ch._parent = self
                self._parent: _Node | None = None

            def GetChildren(self) -> list[_Node]:
                return list(self._children)

            def GetParentControl(self) -> _Node | None:
                return self._parent

        span_active = _Node(name=". Active conversation", control_type="TextControl", rect=_Rect(140, 220, 141, 221))
        span_details = _Node(
            name=". Press return to go to conversation details",
            control_type="TextControl",
            rect=_Rect(140, 221, 141, 222),
        )
        card_div = _Node(
            control_type="GroupControl",
            rect=_Rect(100, 200, 400, 280),
            children=[
                _Node(name="Alice", control_type="TextControl", rect=_Rect(140, 210, 240, 230)),
                span_active,
                span_details,
            ],
        )
        doc = _Node(
            name="Messaging | LinkedIn",
            control_type="DocumentControl",
            rect=_Rect(0, 80, 1200, 900),
            children=[card_div],
        )
        chrome = _Node(
            class_name="Chrome_WidgetWin_1",
            name="Messaging | LinkedIn - Google Chrome",
            children=[doc],
        )
        desktop = _Node(children=[chrome])

        class _FakeAuto:
            def GetRootControl(self) -> _Node:
                return desktop

        snap = WindowsChromeMessagingUIA(_auto=_FakeAuto()).inspect_messaging()
        self.assertEqual(len(snap.rows), 1)
        self.assertEqual(snap.rows[0].title, "Alice")
        self.assertTrue(snap.rows[0].is_active)
        self.assertEqual(snap.rows[0].rect, ScreenRect(100, 200, 400, 280))

    def test_windows_chrome_uia_clips_bottom_row_and_skips_barely_peeking_row(self) -> None:
        class _Rect:
            def __init__(self, left: int, top: int, right: int, bottom: int) -> None:
                self.left = left
                self.top = top
                self.right = right
                self.bottom = bottom

        class _Node:
            def __init__(self, *, name: str = "", control_type: str = "PaneControl", rect: _Rect | None = None, children=None):
                self.ClassName = "Chrome_WidgetWin_1" if control_type == "WindowControl" else "Pane"
                self.Name = name
                self.ControlTypeName = control_type
                self.BoundingRectangle = rect
                self.IsOffscreen = False
                self._children = list(children or [])

            def GetChildren(self):
                return list(self._children)

        row_visible = _Node(
            control_type="ListItemControl",
            rect=_Rect(100, 790, 420, 920),  # bottom extends 20px past viewport 900, 110px visible
            children=[_Node(name="Mostly Visible . Active conversation", control_type="TextControl")],
        )
        row_peeking = _Node(
            control_type="ListItemControl",
            rect=_Rect(100, 888, 420, 1020),  # only 12px visible inside viewport 900 -> skip!
            children=[_Node(name="Barely Peeking", control_type="TextControl")],
        )
        conv_list = _Node(name="Conversation List", control_type="ListControl", children=[row_visible, row_peeking])
        doc = _Node(name="Messaging | LinkedIn", control_type="DocumentControl", rect=_Rect(0, 80, 1400, 900), children=[conv_list])
        desktop = _Node(children=[_Node(name="Messaging | LinkedIn - Google Chrome", control_type="WindowControl", children=[doc])])

        class _FakeAuto:
            def GetRootControl(self):
                return desktop

        snap = WindowsChromeMessagingUIA(_auto=_FakeAuto()).inspect_messaging()
        self.assertEqual(len(snap.rows), 1)
        self.assertEqual(snap.rows[0].rect, ScreenRect(100, 790, 420, 900))

    def test_generate_human_path_has_inconsistent_velocity(self) -> None:
        rng = random.Random(42)
        path = generate_human_path((100, 120), (880, 640), rng=rng)
        delays = [step.delay_s for step in path]
        self.assertGreaterEqual(len(path), 14)
        self.assertEqual((path[-1].x, path[-1].y), (880, 640))
        self.assertGreater(max(delays) / min(delays), 1.8)

    def test_pick_random_screen_point_respects_margins_and_failsafe(self) -> None:
        bounds = ScreenRect(left=0, top=0, right=1920, bottom=1080)
        rng = random.Random(17)
        for _ in range(50):
            x, y = pick_random_screen_point(bounds, margin_px=60, rng=rng)
            self.assertGreaterEqual(x, 60)
            self.assertLessEqual(x, 1860)
            self.assertGreaterEqual(y, 60)
            self.assertLessEqual(y, 1020)
            self.assertFalse(x <= 5 and y <= 5)

    def test_walker_wanders_without_clicking_random_screen_points(self) -> None:
        row0 = ConversationRow(0, "Alice", True, ScreenRect(100, 200, 400, 280), "Alice")
        row1 = ConversationRow(1, "Bob", False, ScreenRect(100, 290, 400, 370), "Bob")
        row1_active = ConversationRow(1, "Bob", True, ScreenRect(100, 290, 400, 370), "Bob . Active conversation")
        ui = _FakeUI(
            [
                MessagingSnapshot("Messaging | LinkedIn", (row0, row1), active_index=0, list_rect=None),
                MessagingSnapshot("Messaging | LinkedIn", (row0, row1), active_index=0, list_rect=None),
                MessagingSnapshot("Messaging | LinkedIn", (row0, row1_active), active_index=1, list_rect=None),
            ]
        )
        receiver = _FakeReceiver(
            [
                CaptureReceipt("c1", "0001.html", "/tmp/0001.html", "linkedin-conversation", "t1", "Alice", 1, "t"),
                CaptureReceipt("c2", "0002.html", "/tmp/0002.html", "linkedin-conversation", "t2", "Bob", 1, "t"),
            ]
        )

        class _HookedInput(_FakeInput):
            def press_hotkey(self, hotkey: str) -> None:
                super().press_hotkey(hotkey)
                receiver.trigger_next()

        class _FixedWanderRng(random.Random):
            def random(self) -> float:
                return 0.10  # Always < default 0.20 wander probability

            def randint(self, a: int, b: int) -> int:
                if (a, b) == (0, 3):
                    return 3
                return super().randint(a, b)

        inp = _HookedInput()
        walker = LinkedInConversationWalker(
            ui=ui,
            input_backend=inp,
            receiver=receiver,
            config=WalkConfig(max_conversations=2, min_delay_s=0.0, max_delay_s=0.0),
            sleep_fn=lambda _: None,
            rng=_FixedWanderRng(5),
        )
        summary = walker.run(log=lambda _: None)

        self.assertEqual(summary.captured_count, 2)
        # 3 random wander moves + 1 final target row move; ONLY the target row is clicked
        self.assertEqual(len(inp.moves), 4)
        self.assertEqual(len(inp.clicks), 1)
        self.assertGreaterEqual(inp.clicks[0][0], 100)
        self.assertLessEqual(inp.clicks[0][0], 400)
        self.assertGreaterEqual(inp.clicks[0][1], 290)
        self.assertLessEqual(inp.clicks[0][1], 370)

    def test_is_linkedin_messaging_url_validation(self) -> None:
        self.assertTrue(is_linkedin_messaging_url("https://www.linkedin.com/messaging/"))
        self.assertTrue(is_linkedin_messaging_url("www.linkedin.com/messaging/thread/2-abc/?trk=1"))
        self.assertTrue(is_linkedin_messaging_url("linkedin.com/messaging"))
        self.assertFalse(is_linkedin_messaging_url("https://www.linkedin.com/feed/"))
        self.assertFalse(is_linkedin_messaging_url("https://www.linkedin.com/checkpoint/challenge/123"))
        self.assertFalse(is_linkedin_messaging_url("https://evil-linkedin.com/messaging/"))

    def test_uia_stops_when_navigated_away_from_messaging_and_ignores_page_search_box(self) -> None:
        class _Rect:
            def __init__(self, left: int, top: int, right: int, bottom: int) -> None:
                self.left, self.top, self.right, self.bottom = left, top, right, bottom

        class _ValPattern:
            def __init__(self, val: str) -> None:
                self.Value = val

        class _Node:
            def __init__(self, *, name="", control_type="PaneControl", rect=None, value="", children=None):
                self.ClassName = "Chrome_WidgetWin_1" if control_type == "WindowControl" else "Pane"
                self.Name = name
                self.ControlTypeName = control_type
                self.BoundingRectangle = rect
                self.IsOffscreen = False
                self._value = value
                self._children = list(children or [])

            def GetChildren(self):
                return list(self._children)

            def GetValuePattern(self):
                return _ValPattern(self._value)

        omnibox = _Node(name="Address and search bar", control_type="EditControl", value="www.linkedin.com/feed/")
        # Inner search box inside DocumentControl should never be mistaken for Omnibox
        search_messages = _Node(name="Search messages", control_type="EditControl", value="linkedin.com/messaging/")
        doc = _Node(
            name="Feed | LinkedIn",
            control_type="DocumentControl",
            rect=_Rect(0, 80, 1400, 900),
            children=[search_messages],
        )
        chrome = _Node(name="Feed | LinkedIn - Google Chrome", control_type="WindowControl", children=[omnibox, doc])
        desktop = _Node(children=[chrome])

        class _FakeAuto:
            def GetRootControl(self):
                return desktop

        snap = WindowsChromeMessagingUIA(_auto=_FakeAuto()).inspect_messaging()
        self.assertEqual(snap.page_url, "www.linkedin.com/feed/")
        self.assertEqual(snap.safety_stop_reason, "navigated_away_from_messaging")
        self.assertEqual(snap.rows, ())

    def test_uia_stops_on_visible_captcha_iframe_and_ignores_hidden_recaptcha(self) -> None:
        class _Rect:
            def __init__(self, left: int, top: int, right: int, bottom: int) -> None:
                self.left, self.top, self.right, self.bottom = left, top, right, bottom

        class _ValPattern:
            def __init__(self, val: str) -> None:
                self.Value = val

        class _Node:
            def __init__(self, *, name="", control_type="PaneControl", rect=None, value="", children=None):
                self.ClassName = "Chrome_WidgetWin_1" if control_type == "WindowControl" else "Pane"
                self.Name = name
                self.ControlTypeName = control_type
                self.BoundingRectangle = rect
                self.IsOffscreen = False
                self._value = value
                self._children = list(children or [])

            def GetChildren(self):
                return list(self._children)

            def GetValuePattern(self):
                return _ValPattern(self._value)

        omnibox = _Node(
            name="Address and search bar",
            control_type="EditControl",
            value="www.linkedin.com/messaging/thread/abc/",
        )
        # Normal 0x0 hidden background reCAPTCHA Enterprise iframe should NOT trip safety check
        hidden_recaptcha = _Node(
            name="reCAPTCHA",
            control_type="DocumentControl",
            rect=_Rect(0, 0, 0, 0),
            value="https://www.google.com/recaptcha/enterprise/anchor",
        )
        # Normal Messaging interop-iframe contains Conversation List -> ignored for CAPTCHA phrases even if a message says "challenge"
        conv_list = _Node(
            name="Conversation List",
            control_type="ListControl",
            children=[
                _Node(
                    control_type="ListItemControl",
                    rect=_Rect(100, 200, 420, 300),
                    children=[_Node(name="Alice Verify challenge . Active conversation", control_type="TextControl")],
                )
            ],
        )
        interop_doc = _Node(
            control_type="DocumentControl",
            rect=_Rect(80, 140, 1200, 880),
            children=[conv_list],
        )
        top_doc = _Node(
            name="Messaging | LinkedIn",
            control_type="DocumentControl",
            rect=_Rect(0, 80, 1400, 900),
            children=[hidden_recaptcha, interop_doc],
        )
        chrome = _Node(
            name="Messaging | LinkedIn - Google Chrome",
            control_type="WindowControl",
            children=[omnibox, top_doc],
        )
        desktop = _Node(children=[chrome])

        class _FakeAuto:
            def GetRootControl(self):
                return desktop

        uia = WindowsChromeMessagingUIA(_auto=_FakeAuto())
        clean_snap = uia.inspect_messaging()
        self.assertIsNone(clean_snap.safety_stop_reason)
        self.assertEqual(len(clean_snap.rows), 1)

        # Now add a visible 360x480 CAPTCHA iframe modal
        visible_captcha = _Node(
            name="recaptcha challenge expires in two minutes",
            control_type="DocumentControl",
            rect=_Rect(450, 220, 810, 700),
            value="https://www.google.com/recaptcha/enterprise/bframe",
        )
        top_doc._children.append(visible_captcha)
        blocked_snap = uia.inspect_messaging()
        self.assertEqual(blocked_snap.safety_stop_reason, "captcha_detected")
        self.assertIn("360x480", blocked_snap.safety_stop_detail or "")

    def test_walker_aborts_immediately_on_safety_stop_before_hotkey_or_next_step(self) -> None:
        row0 = ConversationRow(0, "Alice", True, ScreenRect(100, 200, 400, 280), "Alice")
        row1 = ConversationRow(1, "Bob", False, ScreenRect(100, 290, 400, 370), "Bob")
        ui = _FakeUI(
            [
                MessagingSnapshot("Messaging | LinkedIn", (row0, row1), active_index=0, list_rect=None),
                MessagingSnapshot("Messaging | LinkedIn", (row0, row1), active_index=0, list_rect=None),
                MessagingSnapshot(
                    "Security Verification | LinkedIn",
                    (),
                    active_index=None,
                    list_rect=None,
                    safety_stop_reason="captcha_detected",
                    safety_stop_detail="Visible CAPTCHA iframe (360x480px)",
                ),
            ]
        )
        receiver = _FakeReceiver(
            [CaptureReceipt("c1", "0001.html", "/tmp/0001.html", "linkedin-conversation", "t1", "Alice", 1, "t")]
        )

        class _HookedInput(_FakeInput):
            def press_hotkey(self, hotkey: str) -> None:
                super().press_hotkey(hotkey)
                receiver.trigger_next()

        inp = _HookedInput()
        walker = LinkedInConversationWalker(
            ui=ui,
            input_backend=inp,
            receiver=receiver,
            config=WalkConfig(max_conversations=5, min_delay_s=0.0, max_delay_s=0.0, wander_probability=0.0),
            sleep_fn=lambda _: None,
            rng=random.Random(1),
        )
        summary = walker.run(log=lambda _: None)
        self.assertEqual(summary.captured_count, 1)
        self.assertEqual(summary.stopped_reason, "captcha_detected")
        self.assertEqual(inp.hotkeys, ["ctrl+shift+y"])

    def test_normalize_row_fingerprint_strips_online_status_and_markers(self) -> None:
        a = normalize_row_fingerprint(
            "Status is onlinePhillip Pollard Dec 3 . Active conversation . Press return to go to conversation details"
        )
        b = normalize_row_fingerprint("Phillip Pollard Dec 3")
        self.assertEqual(a, b)
        self.assertEqual(a, "phillip pollard dec 3")

    def test_walker_resume_scrolls_past_seen_rows_to_next_uncaptured(self) -> None:
        list_rect = ScreenRect(100, 180, 420, 700)
        today_row = ConversationRow(0, "Today Contact Dec 10", True, ScreenRect(100, 200, 420, 290), "Today")
        recent_row = ConversationRow(1, "Recent Contact Nov 20", False, ScreenRect(100, 295, 420, 385), "Recent")
        mid_row = ConversationRow(0, "Mid Contact Jul 5", False, ScreenRect(100, 200, 420, 290), "Mid")
        # Volatile "Status is reachable" differs from saved checkpoint "Status is online"
        april_row = ConversationRow(
            0, "Status is reachableApril Contact Apr 12", False, ScreenRect(100, 200, 420, 290), "April"
        )
        next_uncaptured = ConversationRow(
            1, "Before April Contact Apr 10", False, ScreenRect(100, 295, 420, 385), "Before April"
        )
        next_active = ConversationRow(
            1, "Before April Contact Apr 10", True, ScreenRect(100, 295, 420, 385), "Before April"
        )

        # Resume scroll 0 (top of page) -> scroll 1 (mid) -> scroll 2 (finds April + next) -> click waits -> capture loop inspects
        ui = _FakeUI(
            [
                MessagingSnapshot("Messaging | LinkedIn", (today_row, recent_row), active_index=0, list_rect=list_rect),
                MessagingSnapshot("Messaging | LinkedIn", (mid_row,), active_index=None, list_rect=list_rect),
                MessagingSnapshot(
                    "Messaging | LinkedIn", (april_row, next_uncaptured), active_index=None, list_rect=list_rect
                ),
                MessagingSnapshot(
                    "Messaging | LinkedIn", (april_row, next_active), active_index=1, list_rect=list_rect
                ),
                MessagingSnapshot(
                    "Messaging | LinkedIn", (april_row, next_active), active_index=1, list_rect=list_rect
                ),
            ]
        )
        receiver = _FakeReceiver(
            [
                CaptureReceipt(
                    "cap-new", "0001.html", "/tmp/0001.html", "linkedin-conversation", "thread-apr10", "Before April", 2, "t"
                )
            ]
        )

        class _HookedInput(_FakeInput):
            def press_hotkey(self, hotkey: str) -> None:
                super().press_hotkey(hotkey)
                receiver.trigger_next()

        store = InMemoryCheckpointStore()
        store.save(
            SyncCheckpoint(
                platform_connection_id="linkedin-chrome-default",
                resource_type=LinkedInConversationWalker.RESOURCE_TYPE,
                scope_key=LinkedInConversationWalker.SCOPE_KEY,
                checkpoint_data={
                    "last_thread_id": "thread-apr12",
                    "last_uia_title": "Status is onlineApril Contact Apr 12",
                    "last_fingerprint": normalize_row_fingerprint("Status is onlineApril Contact Apr 12"),
                    "seen_thread_ids": ["thread-apr12"],
                    "seen_fingerprints": [normalize_row_fingerprint("Status is onlineApril Contact Apr 12")],
                },
            )
        )

        inp = _HookedInput()
        walker = LinkedInConversationWalker(
            ui=ui,
            input_backend=inp,
            receiver=receiver,
            checkpoint_store=store,
            config=WalkConfig(
                max_conversations=1,
                min_delay_s=0.0,
                max_delay_s=0.0,
                wander_probability=0.0,
                resume_from_checkpoint=True,
            ),
            sleep_fn=lambda _: None,
            rng=random.Random(3),
        )
        summary = walker.run(log=lambda _: None)

        self.assertEqual(summary.captured_count, 1)
        self.assertEqual(summary.captured_thread_ids, ("thread-apr10",))
        self.assertEqual(len(inp.scrolls), 2)
        self.assertEqual(len(inp.clicks), 1)
        self.assertGreaterEqual(inp.clicks[0][1], 295)
        self.assertLessEqual(inp.clicks[0][1], 385)
        saved = store.get(
            "linkedin-chrome-default",
            LinkedInConversationWalker.RESOURCE_TYPE,
            LinkedInConversationWalker.SCOPE_KEY,
        )
        assert saved is not None
        self.assertEqual(saved.checkpoint_data["last_thread_id"], "thread-apr10")
        self.assertEqual(saved.checkpoint_data["last_uia_title"], "Before April Contact Apr 10")

    def test_walker_resume_stops_when_target_not_found_and_scroll_stagnates(self) -> None:
        list_rect = ScreenRect(100, 180, 420, 700)
        row0 = ConversationRow(0, "Only Row Dec 10", True, ScreenRect(100, 200, 420, 290), "Only")
        ui = _FakeUI([MessagingSnapshot("Messaging | LinkedIn", (row0,), active_index=0, list_rect=list_rect)])
        receiver = _FakeReceiver([])
        inp = _FakeInput()

        walker = LinkedInConversationWalker(
            ui=ui,
            input_backend=inp,
            receiver=receiver,
            config=WalkConfig(
                max_conversations=5,
                resume_from_checkpoint=True,
                resume_target="Missing April Person",
                resume_stagnant_limit=2,
                max_resume_scrolls=10,
                min_delay_s=0.0,
                max_delay_s=0.0,
            ),
            sleep_fn=lambda _: None,
            rng=random.Random(1),
        )
        summary = walker.run(log=lambda _: None)
        self.assertEqual(summary.captured_count, 0)
        self.assertEqual(summary.stopped_reason, "resume_target_not_found")
        self.assertEqual(inp.clicks, [])

    def test_extract_thread_id_from_url_and_match_filter_label(self) -> None:
        self.assertEqual(
            extract_thread_id_from_url(
                "https://www.linkedin.com/messaging/thread/02819b85-e6c2-402d-8742-9ee9ef5fa6ed/"
            ),
            "02819b85-e6c2-402d-8742-9ee9ef5fa6ed",
        )
        # Decodes base64 2-... token to canonical UUID
        self.assertEqual(
            extract_thread_id_from_url(
                "https://www.linkedin.com/messaging/thread/2-MDI4MTliODUtZTZjMi00MDJkLTg3NDItOWVlOWVmNWZhNmVkXzIwMA==/"
            ),
            "02819b85-e6c2-402d-8742-9ee9ef5fa6ed",
        )
        self.assertIsNone(extract_thread_id_from_url("https://www.linkedin.com/messaging/"))
        self.assertEqual(match_filter_label("Unread (4)"), ("unread", False))
        self.assertEqual(match_filter_label("Focused, selected"), ("focused", False))
        self.assertEqual(match_filter_label("My Connections"), ("my connections", False))
        self.assertEqual(match_filter_label("Filter messages"), ("filter_menu", True))

    def test_uia_discovers_filter_pills_and_dropdown_menu_items(self) -> None:
        class _Rect:
            def __init__(self, left: int, top: int, right: int, bottom: int) -> None:
                self.left, self.top, self.right, self.bottom = left, top, right, bottom

        class _SelPattern:
            def __init__(self, selected: bool) -> None:
                self.IsSelected = selected

        class _Node:
            def __init__(
                self,
                *,
                name: str = "",
                control_type: str = "PaneControl",
                rect: _Rect | None = None,
                selected: bool = False,
                children=None,
            ) -> None:
                self.ClassName = "Chrome_WidgetWin_1" if control_type == "WindowControl" else "Pane"
                self.Name = name
                self.ControlTypeName = control_type
                self.BoundingRectangle = rect
                self.IsOffscreen = False
                self._selected = selected
                self._children = list(children or [])

            def GetChildren(self):
                return list(self._children)

            def GetSelectionItemPattern(self):
                return _SelPattern(self._selected)

        # Global nav button far above messaging list (>240px above list_rect.top=320) -> ignored
        global_nav = _Node(name="All", control_type="ButtonControl", rect=_Rect(200, 30, 260, 70))
        tab_focused = _Node(name="Focused", control_type="TabItemControl", rect=_Rect(110, 250, 190, 285), selected=True)
        tab_other = _Node(name="Other", control_type="TabItemControl", rect=_Rect(195, 250, 265, 285), selected=False)
        pill_unread = _Node(name="Unread (2)", control_type="ButtonControl", rect=_Rect(110, 288, 185, 315))
        menu_btn = _Node(name="Filter", control_type="ButtonControl", rect=_Rect(290, 288, 350, 315))
        conv_list = _Node(
            name="Conversation List",
            control_type="ListControl",
            children=[
                _Node(
                    control_type="ListItemControl",
                    rect=_Rect(100, 325, 420, 415),
                    children=[_Node(name="Alice . Active conversation", control_type="TextControl")],
                )
            ],
        )
        # Menu popup shown when Filter is clicked
        menu_archived = _Node(name="Archived", control_type="MenuItemControl", rect=_Rect(290, 330, 410, 365))
        menu_spam = _Node(name="Spam", control_type="MenuItemControl", rect=_Rect(290, 366, 410, 400))

        doc = _Node(
            name="Messaging | LinkedIn",
            control_type="DocumentControl",
            rect=_Rect(0, 20, 1400, 900),
            children=[global_nav, tab_focused, tab_other, pill_unread, menu_btn, conv_list, menu_archived, menu_spam],
        )
        desktop = _Node(children=[_Node(name="Messaging | LinkedIn - Google Chrome", control_type="WindowControl", children=[doc])])

        class _FakeAuto:
            def GetRootControl(self):
                return desktop

        uia = WindowsChromeMessagingUIA(_auto=_FakeAuto())
        snap = uia.inspect_messaging()
        self.assertEqual([f.canonical_key for f in snap.filters], ["focused", "other", "unread"])
        self.assertTrue(snap.filters[0].is_selected)
        self.assertFalse(snap.filters[1].is_selected)
        self.assertIsNotNone(snap.filter_menu_button)
        assert snap.filter_menu_button is not None
        self.assertEqual(snap.filter_menu_button.canonical_key, "filter_menu")

        menu_items = uia.inspect_filter_menu_items()
        self.assertIn("archived", [m.canonical_key for m in menu_items])
        self.assertIn("spam", [m.canonical_key for m in menu_items])

    def test_sync_uncaptured_reloads_iterates_filters_skips_seen_and_resets_toggles(self) -> None:
        list_rect = ScreenRect(100, 320, 420, 750)
        f_focused = FilterControl("Focused", "focused", ScreenRect(110, 250, 190, 285), is_selected=True)
        f_unread_off = FilterControl("Unread", "unread", ScreenRect(110, 288, 185, 315), is_selected=False)
        f_unread_on = FilterControl("Unread", "unread", ScreenRect(110, 288, 185, 315), is_selected=True)
        f_other = FilterControl("Other", "other", ScreenRect(195, 250, 265, 285), is_selected=False)
        f_other_on = FilterControl("Other", "other", ScreenRect(195, 250, 265, 285), is_selected=True)
        f_menu = FilterControl("Filter", "filter_menu", ScreenRect(290, 288, 350, 315), is_selected=False, is_menu_trigger=True)
        f_archived_menu = FilterControl("Archived", "archived", ScreenRect(290, 330, 410, 365), is_selected=False)

        row_seen = ConversationRow(0, "Alice Seen Dec 10", True, ScreenRect(100, 330, 420, 410), "Alice")
        row_new_focused = ConversationRow(1, "New Focused Dec 16", False, ScreenRect(100, 415, 420, 495), "New Focused")
        row_new_focused_active = ConversationRow(1, "New Focused Dec 16", True, ScreenRect(100, 415, 420, 495), "New Focused . Active conversation")
        row_unread_only = ConversationRow(0, "Unread Thread Dec 14", False, ScreenRect(100, 330, 420, 410), "Unread Thread")
        row_unread_active = ConversationRow(0, "Unread Thread Dec 14", True, ScreenRect(100, 330, 420, 410), "Unread Thread . Active conversation")
        row_other_only = ConversationRow(0, "Other Thread Dec 15", False, ScreenRect(100, 330, 420, 410), "Other Thread")
        row_other_active = ConversationRow(0, "Other Thread Dec 15", True, ScreenRect(100, 330, 420, 410), "Other Thread . Active conversation")
        row_arch_only = ConversationRow(0, "Archived Thread May 3", False, ScreenRect(100, 330, 420, 410), "Archived Thread")
        row_arch_active = ConversationRow(0, "Archived Thread May 3", True, ScreenRect(100, 330, 420, 410), "Archived Thread . Active conversation")

        class _StatefulSyncUI:
            def __init__(self) -> None:
                self.reloaded = False
                self.active_filter = "focused"
                self.unread_on = False
                self.active_row_title = "Alice Seen Dec 10"

            def focus_chrome_window(self) -> str:
                return "Messaging | LinkedIn - Google Chrome"

            def inspect_filter_menu_items(self) -> tuple[FilterControl, ...]:
                return (f_archived_menu,)

            def inspect_messaging(self) -> MessagingSnapshot:
                if not self.reloaded:
                    return MessagingSnapshot(
                        "Messaging | LinkedIn",
                        (row_seen, row_new_focused),
                        active_index=0,
                        list_rect=list_rect,
                        page_url="https://www.linkedin.com/messaging/thread/t-seen/",
                        filters=(f_focused, f_unread_off, f_other),
                        filter_menu_button=f_menu,
                    )
                if self.unread_on:
                    rows = (
                        row_unread_active if self.active_row_title == row_unread_only.title else row_unread_only,
                    )
                    return MessagingSnapshot(
                        "Messaging | LinkedIn",
                        rows,
                        active_index=0 if rows[0].is_active else None,
                        list_rect=list_rect,
                        page_url="https://www.linkedin.com/messaging/",
                        filters=(f_focused, f_unread_on, f_other),
                        filter_menu_button=f_menu,
                    )
                if self.active_filter == "other":
                    rows = (
                        row_other_active if self.active_row_title == row_other_only.title else row_other_only,
                    )
                    return MessagingSnapshot(
                        "Messaging | LinkedIn",
                        rows,
                        active_index=0 if rows[0].is_active else None,
                        list_rect=list_rect,
                        page_url="https://www.linkedin.com/messaging/",
                        filters=(f_focused, f_unread_off, f_other_on),
                        filter_menu_button=f_menu,
                    )
                if self.active_filter == "archived":
                    rows = (
                        row_arch_active if self.active_row_title == row_arch_only.title else row_arch_only,
                    )
                    return MessagingSnapshot(
                        "Messaging | LinkedIn",
                        rows,
                        active_index=0 if rows[0].is_active else None,
                        list_rect=list_rect,
                        page_url="https://www.linkedin.com/messaging/",
                        filters=(f_focused, f_unread_off, f_other),
                        filter_menu_button=f_menu,
                    )
                # Default: focused
                r1 = row_new_focused_active if self.active_row_title == row_new_focused.title else row_new_focused
                return MessagingSnapshot(
                    "Messaging | LinkedIn",
                    (row_seen, r1),
                    active_index=1 if r1.is_active else 0,
                    list_rect=list_rect,
                    page_url="https://www.linkedin.com/messaging/",
                    filters=(f_focused, f_unread_off, f_other),
                    filter_menu_button=f_menu,
                )

        ui = _StatefulSyncUI()
        receipts = [
            CaptureReceipt("c1", "0001.html", "/tmp/0001.html", "linkedin-conversation", "t-new-focused", "New Focused", 2, "t1"),
            CaptureReceipt("c2", "0002.html", "/tmp/0002.html", "linkedin-conversation", "t-unread", "Unread Thread", 1, "t2"),
            CaptureReceipt("c3", "0003.html", "/tmp/0003.html", "linkedin-conversation", "t-other", "Other Thread", 3, "t3"),
            CaptureReceipt("c4", "0004.html", "/tmp/0004.html", "linkedin-conversation", "t-arch", "Archived Thread", 1, "t4"),
        ]
        receiver = _FakeReceiver(receipts)

        class _SyncInput(_FakeInput):
            def press_hotkey(self, hotkey: str) -> None:
                super().press_hotkey(hotkey)
                if hotkey == "ctrl+r":
                    ui.reloaded = True
                    ui.active_filter = "focused"
                    ui.unread_on = False
                    ui.active_row_title = "Alice Seen Dec 10"
                elif hotkey == "ctrl+shift+y":
                    receiver.trigger_next()

            def click_left(self, hold_min_s: float = 0.055, hold_max_s: float = 0.125) -> None:
                super().click_left(hold_min_s, hold_max_s)
                cx, cy = self.cursor
                if f_unread_off.rect.left <= cx <= f_unread_off.rect.right and f_unread_off.rect.top <= cy <= f_unread_off.rect.bottom:
                    ui.unread_on = not ui.unread_on
                elif f_other.rect.left <= cx <= f_other.rect.right and f_other.rect.top <= cy <= f_other.rect.bottom:
                    ui.active_filter = "other"
                elif f_archived_menu.rect.left <= cx <= f_archived_menu.rect.right and f_archived_menu.rect.top <= cy <= f_archived_menu.rect.bottom:
                    ui.active_filter = "archived"
                elif row_new_focused.rect.top <= cy <= row_new_focused.rect.bottom and ui.active_filter == "focused" and not ui.unread_on:
                    ui.active_row_title = row_new_focused.title
                elif row_unread_only.rect.top <= cy <= row_unread_only.rect.bottom and ui.unread_on:
                    ui.active_row_title = row_unread_only.title
                elif row_other_only.rect.top <= cy <= row_other_only.rect.bottom and ui.active_filter == "other":
                    ui.active_row_title = row_other_only.title
                elif row_arch_only.rect.top <= cy <= row_arch_only.rect.bottom and ui.active_filter == "archived":
                    ui.active_row_title = row_arch_only.title

        store = InMemoryCheckpointStore()
        store.save(
            SyncCheckpoint(
                platform_connection_id="linkedin-chrome-default",
                resource_type=LinkedInConversationWalker.RESOURCE_TYPE,
                scope_key=LinkedInConversationWalker.SCOPE_KEY,
                checkpoint_data={
                    "seen_thread_ids": ["t-seen"],
                    "seen_fingerprints": [normalize_row_fingerprint("Alice Seen Dec 10")],
                },
            )
        )
        inp = _SyncInput()
        clock = [0.0]

        def advance_sleep(dt: float) -> None:
            clock[0] += max(dt, 0.01)

        walker = LinkedInConversationWalker(
            ui=ui,
            input_backend=inp,
            receiver=receiver,
            checkpoint_store=store,
            config=WalkConfig(
                max_conversations=10,
                filters=("Focused", "Unread", "InMail", "Other", "Archived"),
                min_delay_s=0.0,
                max_delay_s=0.0,
                reload_settle_min_s=0.1,
                reload_settle_max_s=0.1,
                wander_probability=0.0,
                max_stagnant_scrolls_per_filter=1,
            ),
            sleep_fn=advance_sleep,
            monotonic_fn=lambda: clock[0],
            rng=random.Random(11),
        )
        summary = walker.sync_uncaptured(log=lambda _: None)

        # Reloaded once with ctrl+r, skipped Alice Seen Dec 10, skipped missing InMail, captured 4 new rows!
        self.assertEqual(inp.hotkeys[0], "ctrl+r")
        self.assertEqual(summary.captured_count, 4)
        self.assertEqual(summary.skipped_count, 1)
        self.assertEqual(
            summary.captured_thread_ids,
            ("t-new-focused", "t-unread", "t-other", "t-arch"),
        )
        self.assertEqual(summary.filters_visited, ("Focused", "Unread", "Other", "Archived"))
        self.assertFalse(ui.unread_on)  # Toggle pill reset after finishing Unread

    def test_sync_uncaptured_skip_known_threads_and_seen_streak_limit(self) -> None:
        list_rect = ScreenRect(100, 320, 420, 750)
        f_focused = FilterControl("Focused", "focused", ScreenRect(110, 250, 190, 285), is_selected=True)
        r0 = ConversationRow(0, "Old One Nov 1", True, ScreenRect(100, 330, 420, 410), "Old One")
        r1 = ConversationRow(1, "Old Two Nov 2", False, ScreenRect(100, 415, 420, 495), "Old Two")
        r2 = ConversationRow(2, "Old Three Nov 3", False, ScreenRect(100, 500, 420, 580), "Old Three")

        class _ReceiverWithKnown(_FakeReceiver):
            def get_known_captures(self, project=None) -> KnownCaptures:
                return KnownCaptures(thread_ids=frozenset({"uuid-old-1", "uuid-old-2"}), titles=frozenset())

        ui = _FakeUI(
            [
                MessagingSnapshot(
                    "Messaging | LinkedIn",
                    (r0, r1, r2),
                    active_index=0,
                    list_rect=list_rect,
                    page_url="https://www.linkedin.com/messaging/thread/uuid-old-1/",
                    filters=(f_focused,),
                ),
            ]
        )
        inp = _FakeInput()
        clock = [0.0]
        walker = LinkedInConversationWalker(
            ui=ui,
            input_backend=inp,
            receiver=_ReceiverWithKnown([]),
            config=WalkConfig(
                max_conversations=10,
                filters=("Focused",),
                skip_known_threads=True,
                seen_streak_limit=1,
                min_delay_s=0.0,
                max_delay_s=0.0,
                reload_settle_min_s=0.01,
                reload_settle_max_s=0.01,
                wander_probability=0.0,
            ),
            sleep_fn=lambda dt: clock.__setitem__(0, clock[0] + max(dt, 0.01)),
            monotonic_fn=lambda: clock[0],
            rng=random.Random(1),
        )
        summary = walker.sync_uncaptured(log=lambda _: None)
        # First row matched known thread ID from URL -> cached & skipped -> seen_streak_limit=1 stopped cleanly!
        self.assertEqual(summary.captured_count, 0)
        self.assertEqual(summary.skipped_count, 1)
        self.assertEqual(inp.hotkeys, ["ctrl+r"])  # Never triggered ctrl+shift+y!

    def test_uia_skips_stale_elements_raising_com_error_on_properties(self) -> None:
        class COMError(Exception):
            pass

        class _RectObj:
            def __init__(self, left, top, right, bottom):
                self.left, self.top, self.right, self.bottom = left, top, right, bottom

        class _StaleNode:
            @property
            def ControlTypeName(self):
                raise COMError(-2147220991, "An event was unable to invoke any of the subscribers")

            @property
            def Name(self):
                raise COMError(-2147220991, "stale")

            @property
            def AriaProperties(self):
                raise COMError(-2147220991, "stale")

            @property
            def AutomationId(self):
                raise COMError(-2147220991, "stale")

            @property
            def ClassName(self):
                raise COMError(-2147220991, "stale")

            def GetChildren(self):
                raise COMError(-2147220991, "stale")

        class _Node:
            def __init__(
                self,
                ctype: str,
                name: str = "",
                rect: tuple[int, int, int, int] | None = None,
                children=(),
                *,
                class_name: str = "",
                automation_id: str = "",
                value: str = "",
            ) -> None:
                self.ControlTypeName = ctype
                self.Name = name
                self.BoundingRectangle = _RectObj(*rect) if rect else None
                self._children = list(children)
                self.ClassName = class_name
                self.AutomationId = automation_id
                self._value = value
                self.AriaProperties = ""

            def GetChildren(self):
                return self._children

            def GetValuePattern(self):
                if not self._value:
                    return None

                class _VP:
                    Value = self._value

                return _VP()

        omnibox = _Node(
            "EditControl",
            "Address and search bar",
            (100, 40, 900, 75),
            automation_id="OmniboxViewViews",
            value="https://www.linkedin.com/messaging/thread/abc/",
        )
        row_ctrl = _Node(
            "ListItemControl",
            "Jane Doe Today. Active conversation. Press return to go to conversation details",
            (100, 330, 420, 420),
        )
        conv_list = _Node(
            "ListControl",
            "Conversation List",
            (100, 320, 420, 800),
            children=[_StaleNode(), row_ctrl],
        )
        focused_btn = _Node("ButtonControl", "Focused", (110, 240, 200, 275))
        doc = _Node(
            "DocumentControl",
            "Messaging | LinkedIn",
            (0, 120, 1920, 1080),
            children=[_StaleNode(), focused_btn, conv_list],
        )
        win = _Node(
            "WindowControl",
            "Messaging | LinkedIn - Google Chrome",
            (0, 0, 1920, 1080),
            children=[_StaleNode(), omnibox, doc],
            class_name="Chrome_WidgetWin_1",
        )
        root = _Node("PaneControl", "Desktop", (0, 0, 1920, 1080), children=[_StaleNode(), win])

        class _FakeAuto:
            def GetRootControl(self):
                return root

        uia = WindowsChromeMessagingUIA(_auto=_FakeAuto())
        snap = uia.inspect_messaging()
        self.assertEqual(snap.page_url, "https://www.linkedin.com/messaging/thread/abc/")
        self.assertEqual(len(snap.rows), 1)
        self.assertTrue(snap.rows[0].is_active)
        self.assertEqual([f.canonical_key for f in snap.filters], ["focused"])

    def test_sync_uncaptured_does_not_skip_new_row_on_stale_previous_url(self) -> None:
        list_rect = ScreenRect(100, 320, 420, 750)
        f_focused = FilterControl("Focused", "focused", ScreenRect(110, 250, 190, 285), is_selected=True)
        r0 = ConversationRow(0, "Amelia Today", True, ScreenRect(100, 330, 420, 410), "Amelia")
        r1 = ConversationRow(1, "Anthony Today", False, ScreenRect(100, 415, 420, 495), "Anthony")
        r2 = ConversationRow(2, "Known Three", False, ScreenRect(100, 500, 420, 580), "Known")

        r0_done = ConversationRow(0, "Amelia Today", False, ScreenRect(100, 330, 420, 410), "Amelia")
        r1_active = ConversationRow(1, "Anthony Today", True, ScreenRect(100, 415, 420, 495), "Anthony")
        r1_done = ConversationRow(1, "Anthony Today", False, ScreenRect(100, 415, 420, 495), "Anthony")
        r2_active = ConversationRow(2, "Known Three", True, ScreenRect(100, 500, 420, 580), "Known")

        class _ReceiverWithKnown(_FakeReceiver):
            def get_known_captures(self, project=None) -> KnownCaptures:
                return KnownCaptures(thread_ids=frozenset({"uuid-known-three"}), titles=frozenset())

        receiver = _ReceiverWithKnown(
            [
                CaptureReceipt("cap-1", "0001.html", "/tmp/0001.html", "linkedin-conversation", "uuid-amelia", "Amelia", 1, "2026-12-16T00:00:00Z"),
                CaptureReceipt("cap-2", "0002.html", "/tmp/0002.html", "linkedin-conversation", "uuid-anthony", "Anthony", 1, "2026-12-16T00:00:10Z"),
            ]
        )

        # Simulate Omnibox URL lagging on Amelia's UUID for Anthony, then settling to uuid-known-three on r2
        snapshots = [
            # reload_messaging before/after + _select_filter + first while loop
            MessagingSnapshot("Messaging | LinkedIn", (r0, r1, r2), 0, list_rect, "https://www.linkedin.com/messaging/thread/uuid-amelia/", filters=(f_focused,)),
            MessagingSnapshot("Messaging | LinkedIn", (r0, r1, r2), 0, list_rect, "https://www.linkedin.com/messaging/thread/uuid-amelia/", filters=(f_focused,)),
            MessagingSnapshot("Messaging | LinkedIn", (r0, r1, r2), 0, list_rect, "https://www.linkedin.com/messaging/thread/uuid-amelia/", filters=(f_focused,)),
            MessagingSnapshot("Messaging | LinkedIn", (r0, r1, r2), 0, list_rect, "https://www.linkedin.com/messaging/thread/uuid-amelia/", filters=(f_focused,)),
            # Next iteration sees r0 checkpointed, moves to r1, clicks r1; Omnibox NEVER leaves uuid-amelia
            MessagingSnapshot("Messaging | LinkedIn", (r0, r1, r2), 0, list_rect, "https://www.linkedin.com/messaging/thread/uuid-amelia/", filters=(f_focused,)),
            MessagingSnapshot("Messaging | LinkedIn", (r0_done, r1_active, r2), 1, list_rect, "https://www.linkedin.com/messaging/thread/uuid-amelia/", filters=(f_focused,)),
            # Note: _wait_for_active_change polls ~1.2s waiting for URL settle (~4 polls)
            MessagingSnapshot("Messaging | LinkedIn", (r0_done, r1_active, r2), 1, list_rect, "https://www.linkedin.com/messaging/thread/uuid-amelia/", filters=(f_focused,)),
            MessagingSnapshot("Messaging | LinkedIn", (r0_done, r1_active, r2), 1, list_rect, "https://www.linkedin.com/messaging/thread/uuid-amelia/", filters=(f_focused,)),
            MessagingSnapshot("Messaging | LinkedIn", (r0_done, r1_active, r2), 1, list_rect, "https://www.linkedin.com/messaging/thread/uuid-amelia/", filters=(f_focused,)),
            MessagingSnapshot("Messaging | LinkedIn", (r0_done, r1_active, r2), 1, list_rect, "https://www.linkedin.com/messaging/thread/uuid-amelia/", filters=(f_focused,)),
            # Next iteration captures r1 (must NOT be skipped!), then moves to r2
            MessagingSnapshot("Messaging | LinkedIn", (r0_done, r1_active, r2), 1, list_rect, "https://www.linkedin.com/messaging/thread/uuid-amelia/", filters=(f_focused,)),
            # Clicks r2: first poll active changes while URL is still stale uuid-amelia, second poll settles to uuid-known-three!
            MessagingSnapshot("Messaging | LinkedIn", (r0_done, r1_done, r2_active), 2, list_rect, "https://www.linkedin.com/messaging/thread/uuid-amelia/", filters=(f_focused,)),
            MessagingSnapshot("Messaging | LinkedIn", (r0_done, r1_done, r2_active), 2, list_rect, "https://www.linkedin.com/messaging/thread/uuid-known-three/", filters=(f_focused,)),
        ]
        ui = _FakeUI(snapshots)
        inp = _FakeInput()
        orig_press = inp.press_hotkey

        def _press(hk: str) -> None:
            orig_press(hk)
            if hk == "ctrl+shift+y":
                receiver.trigger_next()

        inp.press_hotkey = _press
        clock = [0.0]
        walker = LinkedInConversationWalker(
            ui=ui,
            input_backend=inp,
            receiver=receiver,
            config=WalkConfig(
                max_conversations=10,
                filters=("Focused",),
                skip_known_threads=True,
                seen_streak_limit=1,
                min_delay_s=0.0,
                max_delay_s=0.0,
                reload_settle_min_s=0.01,
                reload_settle_max_s=0.01,
                wander_probability=0.0,
            ),
            sleep_fn=lambda dt: clock.__setitem__(0, clock[0] + max(dt, 0.01)),
            monotonic_fn=lambda: clock[0],
            rng=random.Random(1),
        )
        summary = walker.sync_uncaptured(log=lambda _: None)
        self.assertEqual(summary.captured_thread_ids, ("uuid-amelia", "uuid-anthony"))
        self.assertEqual(summary.skipped_count, 1)  # r2 skipped via settled uuid-known-three!

    def test_uia_real_linkedin_dropdown_focused_filter_and_scrolled_list_clipping(self) -> None:
        class _Rect:
            def __init__(self, left: int, top: int, right: int, bottom: int) -> None:
                self.left, self.top, self.right, self.bottom = left, top, right, bottom

        class _Node:
            def __init__(
                self,
                *,
                name: str = "",
                control_type: str = "PaneControl",
                rect: _Rect | None = None,
                aria: str = "",
                children=None,
            ) -> None:
                self.ClassName = "Chrome_WidgetWin_1" if control_type == "WindowControl" else "Pane"
                self.Name = name
                self.ControlTypeName = control_type
                self.BoundingRectangle = rect
                self.AriaProperties = aria
                self.IsOffscreen = False
                self._children = list(children or [])

            def GetChildren(self):
                return list(self._children)

        # Exact geometry observed in Windows Chrome Messaging UIA dump
        btn_focused = _Node(
            name="Focused",
            control_type="ButtonControl",
            rect=_Rect(2047, 328, 2215, 377),
            aria="readonly=true;expanded=false;multiline=false",
        )
        btn_jobs = _Node(
            name="Jobs",
            control_type="ButtonControl",
            rect=_Rect(2239, 328, 2324, 377),
            aria="pressed=false;readonly=true;expanded=false",
        )
        btn_unread = _Node(
            name="Unread",
            control_type="ButtonControl",
            rect=_Rect(2330, 328, 2446, 377),
            aria="pressed=false;readonly=true;expanded=false",
        )
        btn_conn = _Node(
            name="Connections",
            control_type="ButtonControl",
            rect=_Rect(2452, 328, 2624, 377),
            aria="pressed=false;readonly=true;expanded=false",
        )
        btn_inmail = _Node(
            name="InMail",
            control_type="ButtonControl",
            rect=_Rect(2629, 328, 2735, 377),
            aria="pressed=false;readonly=true;expanded=false",
        )
        btn_starred = _Node(
            name="Starred",
            control_type="ButtonControl",
            rect=_Rect(2740, 328, 2856, 377),
            aria="pressed=false;readonly=true;expanded=false",
        )

        # Scrolled-up virtual rows above conv_list.top=389 must be excluded / clipped cleanly
        row_scrolled_out_1 = _Node(
            name="Khanan Dec 11. Press return to go to conversation details",
            control_type="ListItemControl",
            rect=_Rect(2023, 86, 2469, 224),
        )
        row_scrolled_out_2 = _Node(
            name="Matt Dec 10. Press return to go to conversation details",
            control_type="ListItemControl",
            rect=_Rect(2023, 224, 2469, 362),
        )
        row_visible_1 = _Node(
            name="Neil Dec 10. Active conversation. Press return to go to conversation details",
            control_type="ListItemControl",
            rect=_Rect(2023, 362, 2469, 500),
        )
        row_visible_2 = _Node(
            name="Andrew Dec 10. Press return to go to conversation details",
            control_type="ListItemControl",
            rect=_Rect(2023, 500, 2469, 638),
        )
        conv_list = _Node(
            name="Conversation List",
            control_type="ListControl",
            rect=_Rect(2023, 389, 2492, 2087),
            children=[row_scrolled_out_1, row_scrolled_out_2, row_visible_1, row_visible_2],
        )

        popup_group = _Node(
            name="Focused Other Archived Spam",
            control_type="GroupControl",
            rect=_Rect(2047, 388, 2299, 617),
            children=[
                _Node(name="Focused", control_type="ButtonControl", rect=_Rect(2047, 394, 2299, 449)),
                _Node(name="Other", control_type="ButtonControl", rect=_Rect(2047, 449, 2299, 504)),
                _Node(name="Archived", control_type="ButtonControl", rect=_Rect(2047, 504, 2299, 559)),
                _Node(name="Spam", control_type="ButtonControl", rect=_Rect(2047, 559, 2299, 614)),
            ],
        )

        doc = _Node(
            name="Messaging | LinkedIn",
            control_type="DocumentControl",
            rect=_Rect(1922, 131, 3839, 2087),
            children=[btn_focused, btn_jobs, btn_unread, btn_conn, btn_inmail, btn_starred, popup_group, conv_list],
        )
        desktop = _Node(children=[_Node(name="Messaging | LinkedIn - Google Chrome", control_type="WindowControl", children=[doc])])

        class _FakeAuto:
            def GetRootControl(self):
                return desktop

        uia = WindowsChromeMessagingUIA(_auto=_FakeAuto())
        snap = uia.inspect_messaging()
        self.assertEqual([f.canonical_key for f in snap.filters], ["focused", "jobs", "unread", "my connections", "inmail", "starred"])
        self.assertTrue(snap.filters[0].is_selected)
        self.assertIsNotNone(snap.filter_menu_button)
        assert snap.filter_menu_button is not None
        self.assertEqual(snap.filter_menu_button.canonical_key, "focused")
        # Scrolled-above-list rows (y<389) are not returned; partial top row clips to 389..500
        self.assertEqual(len(snap.rows), 2)
        self.assertEqual(snap.rows[0].rect.top, 389)
        self.assertTrue(snap.rows[0].is_active)

        menu_items = uia.inspect_filter_menu_items()
        self.assertEqual([m.canonical_key for m in menu_items], ["focused", "other", "archived", "spam"])
        self.assertTrue(all(m.rect.top >= 394 for m in menu_items))

    def test_sync_uncaptured_defaults_to_dropdown_buckets_only_skipping_toggle_buttons(self) -> None:
        list_rect = ScreenRect(2023, 389, 2492, 900)
        trigger_rect = ScreenRect(2047, 328, 2215, 377)
        # Toggle pills that must NOT be clicked under default filters
        toggle_unread = FilterControl("Unread", "unread", ScreenRect(2330, 328, 2446, 377))
        toggle_inmail = FilterControl("InMail", "inmail", ScreenRect(2629, 328, 2735, 377))

        menu_other = FilterControl("Other", "other", ScreenRect(2047, 449, 2299, 504))
        menu_arch = FilterControl("Archived", "archived", ScreenRect(2047, 504, 2299, 559))
        menu_spam = FilterControl("Spam", "spam", ScreenRect(2047, 559, 2299, 614))

        rows_by_mode = {
            "focused": (ConversationRow(0, "Focused Thread", True, ScreenRect(2023, 395, 2469, 500), "Focused Thread"),),
            "other": (ConversationRow(0, "Other Thread", True, ScreenRect(2023, 395, 2469, 500), "Other Thread"),),
            "archived": (ConversationRow(0, "Archived Thread", True, ScreenRect(2023, 395, 2469, 500), "Archived Thread"),),
            "spam": (ConversationRow(0, "Spam Thread", True, ScreenRect(2023, 395, 2469, 500), "Spam Thread"),),
        }

        class _DropdownUI:
            def __init__(self) -> None:
                self.mode = "focused"
                self.expanded = False

            def focus_chrome_window(self) -> str:
                return "Messaging | LinkedIn - Google Chrome"

            def inspect_filter_menu_items(self) -> tuple[FilterControl, ...]:
                return (
                    FilterControl("Focused", "focused", ScreenRect(2047, 394, 2299, 449)),
                    menu_other,
                    menu_arch,
                    menu_spam,
                )

            def inspect_messaging(self) -> MessagingSnapshot:
                trig = FilterControl(
                    self.mode.capitalize(),
                    self.mode,
                    trigger_rect,
                    is_selected=True,
                    is_menu_trigger=True,
                    is_expanded=self.expanded,
                )
                return MessagingSnapshot(
                    "Messaging | LinkedIn",
                    rows_by_mode[self.mode],
                    active_index=0,
                    list_rect=list_rect,
                    page_url="https://www.linkedin.com/messaging/",
                    filters=(trig, toggle_unread, toggle_inmail),
                    filter_menu_button=trig,
                )

        ui = _DropdownUI()
        receipts = [
            CaptureReceipt("c1", "0001.html", "/tmp/0001.html", "linkedin-conversation", "t-focused", "F", 1, "t1"),
            CaptureReceipt("c2", "0002.html", "/tmp/0002.html", "linkedin-conversation", "t-other", "O", 1, "t2"),
            CaptureReceipt("c3", "0003.html", "/tmp/0003.html", "linkedin-conversation", "t-archived", "A", 1, "t3"),
            CaptureReceipt("c4", "0004.html", "/tmp/0004.html", "linkedin-conversation", "t-spam", "S", 1, "t4"),
        ]
        receiver = _FakeReceiver(receipts)

        class _DropdownInput(_FakeInput):
            def press_hotkey(self, hotkey: str) -> None:
                super().press_hotkey(hotkey)
                if hotkey == "ctrl+r":
                    ui.mode = "focused"
                    ui.expanded = False
                elif hotkey == "ctrl+shift+y":
                    receiver.trigger_next()
                elif hotkey == "escape":
                    ui.expanded = False

            def click_left(self, hold_min_s: float = 0.055, hold_max_s: float = 0.125) -> None:
                super().click_left(hold_min_s, hold_max_s)
                cx, cy = self.cursor
                if trigger_rect.left <= cx <= trigger_rect.right and trigger_rect.top <= cy <= trigger_rect.bottom:
                    ui.expanded = not ui.expanded
                elif menu_other.rect.left <= cx <= menu_other.rect.right and menu_other.rect.top <= cy <= menu_other.rect.bottom:
                    ui.mode = "other"
                    ui.expanded = False
                elif menu_arch.rect.left <= cx <= menu_arch.rect.right and menu_arch.rect.top <= cy <= menu_arch.rect.bottom:
                    ui.mode = "archived"
                    ui.expanded = False
                elif menu_spam.rect.left <= cx <= menu_spam.rect.right and menu_spam.rect.top <= cy <= menu_spam.rect.bottom:
                    ui.mode = "spam"
                    ui.expanded = False

        clock = [0.0]
        inp = _DropdownInput()
        walker = LinkedInConversationWalker(
            ui=ui,
            input_backend=inp,
            receiver=receiver,
            config=WalkConfig(
                max_conversations=10,
                min_delay_s=0.0,
                max_delay_s=0.0,
                reload_settle_min_s=0.01,
                reload_settle_max_s=0.01,
                wander_probability=0.0,
            ),
            sleep_fn=lambda dt: clock.__setitem__(0, clock[0] + max(dt, 0.01)),
            monotonic_fn=lambda: clock[0],
            rng=random.Random(1),
        )
        summary = walker.sync_uncaptured(log=lambda _: None)
        self.assertEqual(summary.filters_visited, ("Focused", "Other", "Archived", "Spam"))
        self.assertEqual(summary.captured_thread_ids, ("t-focused", "t-other", "t-archived", "t-spam"))
        # None of the toggle pills to the right (x >= 2330) were ever clicked
        self.assertFalse(any(cx >= 2330 for cx, _cy in inp.clicks))

    def test_parse_hotkey_left_and_alt_plus_left(self) -> None:
        self.assertEqual(parse_hotkey("alt+left"), ([0x12], 0x25))
        self.assertEqual(parse_hotkey("ctrl+l"), ([0x11], ord("L")))

    def test_is_linkedin_notifications_url_and_classify_page(self) -> None:
        self.assertTrue(is_linkedin_notifications_url("https://www.linkedin.com/notifications/"))
        self.assertTrue(is_linkedin_notifications_url("linkedin.com/notifications/?filter=mentions"))
        self.assertFalse(is_linkedin_notifications_url("https://www.linkedin.com/messaging/"))
        self.assertEqual(classify_linkedin_page("https://www.linkedin.com/notifications/"), "notifications")
        self.assertEqual(classify_linkedin_page("https://www.linkedin.com/feed/update/urn:li:activity:123/"), "post")
        self.assertEqual(
            classify_linkedin_page(
                "https://www.linkedin.com/feed/foryou/?highlightedUpdateUrn=urn%3Ali%3Aactivity%3A7538981316499906560&highlightedUpdateType=MENTIONED_YOU_IN_THIS"
            ),
            "post",
        )
        self.assertEqual(classify_linkedin_page("https://www.linkedin.com/posts/jane-doe_ai-activity-123/"), "post")
        self.assertEqual(classify_linkedin_page("https://www.linkedin.com/messaging/thread/abc/"), "messaging")
        self.assertEqual(classify_linkedin_page("https://www.linkedin.com/in/jane-doe/"), "other")

    def test_normalize_notification_fingerprint_stable_across_unread_and_time(self) -> None:
        fp1 = normalize_notification_fingerprint(
            "Unread notification. Jane Doe mentioned you in a post: Excited to share 2m Mark as read"
        )
        fp2 = normalize_notification_fingerprint(
            "Jane Doe mentioned you in a post: Excited to share 3m Open the options list"
        )
        self.assertEqual(fp1, fp2)
        self.assertIn("jane doe mentioned you in a post", fp1)

    def test_uia_discovers_notifications_and_safe_target_rect_avoiding_avatar_and_menu(self) -> None:
        class _Rect:
            def __init__(self, left: int, top: int, right: int, bottom: int) -> None:
                self.left, self.top, self.right, self.bottom = left, top, right, bottom

        class _Node:
            def __init__(
                self,
                *,
                name: str = "",
                control_type: str = "PaneControl",
                rect: _Rect | None = None,
                aria: str = "",
                value: str = "",
                automation_id: str = "",
                children=None,
            ) -> None:
                self.ClassName = "Chrome_WidgetWin_1" if control_type == "WindowControl" else "Pane"
                self.Name = name
                self.ControlTypeName = control_type
                self.BoundingRectangle = rect
                self.AriaProperties = aria
                self._value = value
                self.AutomationId = automation_id
                self.IsOffscreen = False
                self._children = list(children or [])

            def GetChildren(self):
                return list(self._children)

            def GetValuePattern(self):
                if not self._value:
                    return None

                class _VP:
                    Value = self._value

                return _VP()

        omnibox = _Node(
            name="Address and search bar",
            control_type="EditControl",
            rect=_Rect(200, 40, 1200, 75),
            automation_id="OmniboxViewViews",
            value="https://www.linkedin.com/notifications/",
        )
        # Global nav button at top should be ignored by notification filter discovery
        nav_jobs = _Node(name="Jobs", control_type="ButtonControl", rect=_Rect(600, 131, 690, 200))
        pill_all = _Node(name="All", control_type="ButtonControl", rect=_Rect(520, 235, 590, 275), aria="pressed=true")
        pill_mentions = _Node(name="Mentions", control_type="ButtonControl", rect=_Rect(600, 235, 720, 275), aria="pressed=false")

        promo_card = _Node(
            name="Manage your notifications",
            control_type="GroupControl",
            rect=_Rect(100, 235, 420, 380),
        )
        card1_avatar = _Node(name="Jane Doe", control_type="HyperlinkControl", rect=_Rect(530, 315, 595, 380))
        card1_body = _Node(
            name="Jane Doe mentioned you in a post: Big AI Summit",
            control_type="HyperlinkControl",
            rect=_Rect(605, 315, 1110, 400),
        )
        card1_opts = _Node(name="More options", control_type="ButtonControl", rect=_Rect(1120, 315, 1170, 360))
        card1 = _Node(
            name="Unread notification. Jane Doe mentioned you in a post 2h Mark as read",
            control_type="ArticleControl",
            rect=_Rect(520, 300, 1180, 430),
            children=[card1_avatar, card1_body, card1_opts],
        )
        card2 = _Node(
            name="Bob Smith commented on a post where you were mentioned 1d",
            control_type="ArticleControl",
            rect=_Rect(520, 432, 1180, 560),
        )

        doc = _Node(
            name="Notifications | LinkedIn",
            control_type="DocumentControl",
            rect=_Rect(0, 120, 1920, 1080),
            children=[nav_jobs, pill_all, pill_mentions, promo_card, card1, card2],
        )
        win = _Node(
            name="Notifications | LinkedIn - Google Chrome",
            control_type="WindowControl",
            rect=_Rect(0, 0, 1920, 1080),
            children=[omnibox, doc],
        )
        root = _Node(children=[win])

        class _FakeAuto:
            def GetRootControl(self):
                return root

        snap = WindowsChromeMessagingUIA(_auto=_FakeAuto()).inspect_notifications()
        self.assertEqual([f.canonical_key for f in snap.filters], ["all", "mentions"])
        self.assertTrue(snap.filters[0].is_selected)
        self.assertEqual(len(snap.items), 2)
        self.assertTrue(snap.items[0].is_unread)
        self.assertTrue(snap.items[0].is_mention_hint)
        # Card 1 chose wide body link avoiding left avatar (<=595) & right options (>=1120)
        self.assertEqual(snap.items[0].target_rect, ScreenRect(605, 315, 1110, 400))
        # Card 2 fell back to middle band avoiding outer left/right 22%/24%
        self.assertGreater(snap.items[1].target_rect.left, card2.BoundingRectangle.left + 100)
        self.assertLess(snap.items[1].target_rect.right, card2.BoundingRectangle.right - 100)

    def test_uia_discovers_post_expand_buttons_excluding_global_nav_more(self) -> None:
        class _Rect:
            def __init__(self, left: int, top: int, right: int, bottom: int) -> None:
                self.left, self.top, self.right, self.bottom = left, top, right, bottom

        class _Node:
            def __init__(self, *, name: str = "", control_type: str = "PaneControl", rect=None, value: str = "", automation_id: str = "", children=None):
                self.ClassName = "Chrome_WidgetWin_1" if control_type == "WindowControl" else "Pane"
                self.Name = name
                self.ControlTypeName = control_type
                self.BoundingRectangle = rect
                self._value = value
                self.AutomationId = automation_id
                self.AriaProperties = ""
                self.IsOffscreen = False
                self._children = list(children or [])

            def GetChildren(self):
                return list(self._children)

            def GetValuePattern(self):
                if not self._value:
                    return None

                class _VP:
                    Value = self._value

                return _VP()

        omnibox = _Node(
            name="Address bar",
            control_type="EditControl",
            rect=_Rect(100, 40, 1200, 75),
            automation_id="OmniboxViewViews",
            value="https://www.linkedin.com/feed/update/urn:li:activity:999/",
        )
        nav_more = _Node(name="More", control_type="ButtonControl", rect=_Rect(1200, 130, 1280, 190))
        see_more_options = _Node(name="See more messaging options", control_type="ButtonControl", rect=_Rect(900, 240, 960, 280))
        post_ellipsis = _Node(name="…more", control_type="ButtonControl", rect=_Rect(620, 460, 710, 492))
        comment_see_more = _Node(name="see more", control_type="ButtonControl", rect=_Rect(650, 740, 740, 770))

        doc = _Node(
            name="Post | LinkedIn",
            control_type="DocumentControl",
            rect=_Rect(0, 120, 1920, 1080),
            children=[nav_more, see_more_options, post_ellipsis, comment_see_more],
        )
        win = _Node(
            name="Post | LinkedIn - Google Chrome",
            control_type="WindowControl",
            rect=_Rect(0, 0, 1920, 1080),
            children=[omnibox, doc],
        )
        root = _Node(children=[win])

        class _FakeAuto:
            def GetRootControl(self):
                return root

        post_snap = WindowsChromeMessagingUIA(_auto=_FakeAuto()).inspect_post_expansions()
        self.assertEqual(post_snap.page_kind, "post")
        self.assertEqual([b.name for b in post_snap.expand_buttons], ["…more", "see more"])

    def test_notification_walker_navigates_clicks_expands_returns_and_advances(self) -> None:
        list_rect = ScreenRect(520, 300, 1180, 900)
        f_all = FilterControl("All", "all", ScreenRect(520, 235, 590, 275), is_selected=True)
        f_mentions = FilterControl("Mentions", "mentions", ScreenRect(600, 235, 720, 275), is_selected=False)
        f_mentions_on = FilterControl("Mentions", "mentions", ScreenRect(600, 235, 720, 275), is_selected=True)

        n1_unread = NotificationItem(
            0,
            "Unread notification. Jane Doe mentioned you in a post 2m Mark as read",
            ScreenRect(520, 300, 1180, 420),
            ScreenRect(600, 315, 1100, 405),
            True,
            "n1",
            is_mention_hint=True,
        )
        n1_read = NotificationItem(
            0,
            "Jane Doe mentioned you in a post 3m Open the options list",
            ScreenRect(520, 300, 1180, 420),
            ScreenRect(600, 315, 1100, 405),
            False,
            "n1",
            is_mention_hint=True,
        )
        n2 = NotificationItem(
            1,
            "Bob Smith mentioned you in a conversation 1h",
            ScreenRect(520, 425, 1180, 545),
            ScreenRect(600, 440, 1100, 530),
            False,
            "n2",
            is_mention_hint=True,
        )

        expand_btn = ExpandButton("…more", ScreenRect(620, 460, 710, 492))

        class _StatefulNotifUI:
            def __init__(self) -> None:
                self.url = "about:blank"
                self.filter_key = "all"
                self.post_expanded = False
                self.n1_read = False

            def focus_chrome_window(self) -> str:
                return "LinkedIn - Google Chrome"

            def inspect_notifications(self, *, require_linkedin_host: bool = True) -> NotificationSnapshot:
                if require_linkedin_host and "linkedin.com" not in self.url:
                    return NotificationSnapshot("Tab", (), None, self.url, "other", "navigated_away_from_linkedin", "off")
                filters = (f_all, f_mentions_on) if self.filter_key == "mentions" else (f_all, f_mentions)
                items = (n1_read if self.n1_read else n1_unread, n2) if is_linkedin_notifications_url(self.url) else ()
                return NotificationSnapshot(
                    "Notifications | LinkedIn",
                    items,
                    list_rect if items else None,
                    self.url,
                    classify_linkedin_page(self.url),
                    filters=filters,
                )

            def inspect_post_expansions(self) -> PostExpansionSnapshot:
                kind = classify_linkedin_page(self.url)
                btns = () if (kind != "post" or self.post_expanded) else (expand_btn,)
                return PostExpansionSnapshot(
                    "Post | LinkedIn",
                    btns,
                    self.url,
                    kind,
                    ScreenRect(400, 200, 1300, 950),
                )

        ui = _StatefulNotifUI()

        class _NotifInput(_FakeInput):
            def type_text(self, text: str) -> None:
                super().type_text(text)
                self._pending_url = text

            def press_hotkey(self, hotkey: str) -> None:
                super().press_hotkey(hotkey)
                if hotkey == "enter" and getattr(self, "_pending_url", ""):
                    ui.url = self._pending_url
                    self._pending_url = ""
                elif hotkey == "alt+left":
                    ui.url = "https://www.linkedin.com/notifications/"

            def click_left(self, hold_min_s: float = 0.055, hold_max_s: float = 0.125) -> None:
                super().click_left(hold_min_s, hold_max_s)
                cx, cy = self.cursor
                if f_mentions.rect.left <= cx <= f_mentions.rect.right and f_mentions.rect.top <= cy <= f_mentions.rect.bottom:
                    ui.filter_key = "mentions"
                elif n1_unread.target_rect.left <= cx <= n1_unread.target_rect.right and n1_unread.target_rect.top <= cy <= n1_unread.target_rect.bottom:
                    ui.n1_read = True
                    ui.post_expanded = False
                    ui.url = "https://www.linkedin.com/feed/update/urn:li:activity:111/"
                elif expand_btn.rect.left <= cx <= expand_btn.rect.right and expand_btn.rect.top <= cy <= expand_btn.rect.bottom:
                    ui.post_expanded = True
                elif n2.target_rect.left <= cx <= n2.target_rect.right and n2.target_rect.top <= cy <= n2.target_rect.bottom:
                    ui.url = "https://www.linkedin.com/messaging/thread/abc/"

        clock = [0.0]
        inp = _NotifInput()
        walker = LinkedInNotificationWalker(
            ui=ui,
            input_backend=inp,
            config=NotificationWalkConfig(
                notification_filter="Mentions",
                max_notifications=2,
                min_delay_s=0.0,
                max_delay_s=0.0,
                post_dwell_min_s=0.0,
                post_dwell_max_s=0.0,
                expand_scroll_attempts=0,
                wander_probability=0.0,
            ),
            sleep_fn=lambda dt: clock.__setitem__(0, clock[0] + max(dt, 0.01)),
            monotonic_fn=lambda: clock[0],
            rng=random.Random(1),
        )
        summary = walker.run(log=lambda _: None)
        self.assertEqual(summary.stopped_reason, "max_notifications_reached")
        self.assertEqual(summary.visited_count, 2)
        self.assertEqual(summary.expanded_count, 1)
        self.assertEqual(summary.visited[0].destination_kind, "post")
        self.assertEqual(summary.visited[0].expansions_clicked, 1)
        self.assertEqual(summary.visited[1].destination_kind, "messaging")
        self.assertEqual(inp.typed, ["https://www.linkedin.com/notifications/"])
        self.assertIn("ctrl+l", inp.hotkeys)
        self.assertIn("enter", inp.hotkeys)
        self.assertEqual(inp.hotkeys.count("alt+left"), 2)

    def test_notification_walker_aborts_on_captcha(self) -> None:
        class _CaptchaUI:
            def focus_chrome_window(self) -> str:
                return "LinkedIn - Google Chrome"

            def inspect_notifications(self, *, require_linkedin_host: bool = True) -> NotificationSnapshot:
                return NotificationSnapshot(
                    "LinkedIn",
                    (),
                    None,
                    "https://www.linkedin.com/notifications/",
                    "notifications",
                    safety_stop_reason="captcha_detected",
                    safety_stop_detail="Visible CAPTCHA challenge",
                )

            def inspect_post_expansions(self) -> PostExpansionSnapshot:
                raise AssertionError("Should not inspect post after safety stop")

        summary = LinkedInNotificationWalker(
            ui=_CaptchaUI(),
            input_backend=_FakeInput(),
            sleep_fn=lambda _dt: None,
        ).run(log=lambda _: None)
        self.assertEqual(summary.stopped_reason, "captcha_detected")
        self.assertEqual(summary.visited_count, 0)

    def test_uia_discovers_tall_4k_and_indented_top_notification_cards(self) -> None:
        class _Rect:
            def __init__(self, left: int, top: int, right: int, bottom: int) -> None:
                self.left, self.top, self.right, self.bottom = left, top, right, bottom

        class _Node:
            def __init__(self, *, name="", control_type="PaneControl", rect=None, value="", automation_id="", children=None):
                self.ClassName = "Chrome_WidgetWin_1" if control_type == "WindowControl" else "Pane"
                self.Name = name
                self.ControlTypeName = control_type
                self.BoundingRectangle = rect
                self._value = value
                self.AutomationId = automation_id
                self.AriaProperties = ""
                self.IsOffscreen = False
                self._children = list(children or [])

            def GetChildren(self):
                return list(self._children)

            def GetValuePattern(self):
                if not self._value:
                    return None

                class _VP:
                    Value = self._value

                return _VP()

        omnibox = _Node(
            name="Address bar",
            control_type="EditControl",
            rect=_Rect(100, 40, 1200, 75),
            automation_id="OmniboxViewViews",
            value="https://www.linkedin.com/notifications/?filter=mentions",
        )
        # Tall (500px) & slightly indented top mention card on 4K DPI must still be #0!
        top_mention = _Node(
            name="Unread notification. Alice mentioned you in a post with preview 10m",
            control_type="ArticleControl",
            rect=_Rect(1040, 260, 2060, 760),
        )
        c1 = _Node(
            name="Bob mentioned you in a comment 1h",
            control_type="ArticleControl",
            rect=_Rect(1000, 770, 2100, 960),
        )
        c2 = _Node(
            name="Carol mentioned you in a post 2h",
            control_type="ArticleControl",
            rect=_Rect(1000, 965, 2100, 1155),
        )
        doc = _Node(
            name="Notifications | LinkedIn",
            control_type="DocumentControl",
            rect=_Rect(0, 131, 3839, 2087),
            children=[top_mention, c1, c2],
        )
        win = _Node(
            name="Notifications | LinkedIn - Google Chrome",
            control_type="WindowControl",
            rect=_Rect(0, 0, 3839, 2087),
            children=[omnibox, doc],
        )
        root = _Node(children=[win])

        class _FakeAuto:
            def GetRootControl(self):
                return root

        snap = WindowsChromeMessagingUIA(_auto=_FakeAuto()).inspect_notifications()
        self.assertEqual(len(snap.items), 3)
        self.assertIn("Alice mentioned you", snap.items[0].title)

    def test_uia_discovers_post_expand_with_empty_button_name_or_text_span(self) -> None:
        class _Rect:
            def __init__(self, left: int, top: int, right: int, bottom: int) -> None:
                self.left, self.top, self.right, self.bottom = left, top, right, bottom

        class _Node:
            def __init__(self, *, name="", control_type="PaneControl", rect=None, value="", automation_id="", children=None):
                self.ClassName = "Chrome_WidgetWin_1" if control_type == "WindowControl" else "Pane"
                self.Name = name
                self.ControlTypeName = control_type
                self.BoundingRectangle = rect
                self._value = value
                self.AutomationId = automation_id
                self.AriaProperties = ""
                self.IsOffscreen = False
                self._children = list(children or [])

            def GetChildren(self):
                return list(self._children)

            def GetValuePattern(self):
                if not self._value:
                    return None

                class _VP:
                    Value = self._value

                return _VP()

        omnibox = _Node(
            name="Address bar",
            control_type="EditControl",
            rect=_Rect(100, 40, 1200, 75),
            automation_id="OmniboxViewViews",
            value="https://www.linkedin.com/feed/update/urn:li:activity:999/",
        )
        btn_empty_name = _Node(
            name="",
            control_type="ButtonControl",
            rect=_Rect(1500, 520, 1590, 555),
            children=[_Node(name="... more", control_type="TextControl", rect=_Rect(1505, 524, 1585, 550))],
        )
        bare_span = _Node(
            name="…more",
            control_type="TextControl",
            rect=_Rect(1500, 820, 1580, 850),
        )
        doc = _Node(
            name="Post | LinkedIn",
            control_type="DocumentControl",
            rect=_Rect(0, 131, 3839, 2087),
            children=[btn_empty_name, bare_span],
        )
        win = _Node(
            name="Post | LinkedIn - Google Chrome",
            control_type="WindowControl",
            rect=_Rect(0, 0, 3839, 2087),
            children=[omnibox, doc],
        )
        root = _Node(children=[win])

        class _FakeAuto:
            def GetRootControl(self):
                return root

        snap = WindowsChromeMessagingUIA(_auto=_FakeAuto()).inspect_post_expansions()
        self.assertEqual([b.name for b in snap.expand_buttons], ["... more", "…more"])

    def test_uia_primary_content_preserves_full_notification_card_and_ignores_sidebar(self) -> None:
        class _Rect:
            def __init__(self, left: int, top: int, right: int, bottom: int) -> None:
                self.left, self.top, self.right, self.bottom = left, top, right, bottom

        class _Node:
            def __init__(self, *, name="", control_type="PaneControl", rect=None, value="", automation_id="", children=None):
                self.ClassName = "Chrome_WidgetWin_1" if control_type == "WindowControl" else "Pane"
                self.Name = name
                self.ControlTypeName = control_type
                self.BoundingRectangle = rect
                self._value = value
                self.AutomationId = automation_id
                self.AriaProperties = ""
                self.IsOffscreen = False
                self._children = list(children or [])

            def GetChildren(self):
                return list(self._children)

            def GetValuePattern(self):
                if not self._value:
                    return None

                class _VP:
                    Value = self._value

                return _VP()

        omnibox = _Node(
            name="Address bar",
            control_type="EditControl",
            rect=_Rect(100, 40, 1200, 75),
            automation_id="OmniboxViewViews",
            value="https://www.linkedin.com/notifications/",
        )
        sidebar_promo = _Node(
            name="Premium View Zack Kass profile Korza Premium profile",
            control_type="GroupControl",
            rect=_Rect(2023, 245, 2347, 608),
        )
        filter_bar = _Node(
            name="My posts All Jobs My posts Mentions All Jobs My posts Mentions",
            control_type="GroupControl",
            rect=_Rect(2383, 245, 3211, 329),
            children=[
                _Node(name="All", control_type="CheckBoxControl", rect=_Rect(2407, 287, 2469, 311)),
                _Node(name="Jobs", control_type="CheckBoxControl", rect=_Rect(2480, 287, 2559, 311)),
                _Node(name="My posts", control_type="CheckBoxControl", rect=_Rect(2570, 287, 2694, 311)),
                _Node(name="Mentions", control_type="CheckBoxControl", rect=_Rect(2705, 287, 2832, 311)),
            ],
        )
        inner_snippet = _Node(
            name="72% dos brasileiros topam ter um agente de IA nas suas compras",
            control_type="GroupControl",
            rect=_Rect(2460, 425, 3120, 495),
        )
        card0 = _Node(
            name="More options mentioned you in a post. 14 reactions 58m Lucas de Medeiros Henrique",
            control_type="GroupControl",
            rect=_Rect(2383, 347, 3211, 551),
            children=[inner_snippet],
        )
        card1 = _Node(
            name="More options mentioned you in a post. 9 reactions 2h Vihan Sharma",
            control_type="GroupControl",
            rect=_Rect(2383, 551, 3211, 763),
        )
        primary_content = _Node(
            name="Primary content",
            control_type="GroupControl",
            rect=_Rect(2383, 245, 3211, 2593),
            children=[filter_bar, card0, card1],
        )
        doc = _Node(
            name="Notifications | LinkedIn",
            control_type="DocumentControl",
            rect=_Rect(1922, 131, 3839, 2087),
            children=[sidebar_promo, primary_content],
        )
        win = _Node(
            name="Notifications | LinkedIn - Google Chrome",
            control_type="WindowControl",
            rect=_Rect(1911, 0, 3849, 2097),
            children=[omnibox, doc],
        )
        root = _Node(children=[win])

        class _FakeAuto:
            def GetRootControl(self):
                return root

        snap = WindowsChromeMessagingUIA(_auto=_FakeAuto()).inspect_notifications()
        self.assertEqual([f.canonical_key for f in snap.filters], ["all", "jobs", "my posts", "mentions"])
        self.assertEqual(len(snap.items), 2)
        self.assertTrue(snap.items[0].is_mention_hint)
        self.assertIn("Lucas de Medeiros Henrique", snap.items[0].title)
        self.assertNotIn("Premium", snap.items[0].title)

    def test_uia_discovers_aria_hidden_more_in_clamped_highlighted_post(self) -> None:
        class _Rect:
            def __init__(self, left: int, top: int, right: int, bottom: int) -> None:
                self.left, self.top, self.right, self.bottom = left, top, right, bottom

        class _Node:
            def __init__(
                self,
                *,
                name="",
                control_type="PaneControl",
                rect=None,
                value="",
                automation_id="",
                offscreen=False,
                children=None,
            ):
                self.ClassName = "Chrome_WidgetWin_1" if control_type == "WindowControl" else "Pane"
                self.Name = name
                self.ControlTypeName = control_type
                self.BoundingRectangle = rect
                self._value = value
                self.AutomationId = automation_id
                self.AriaProperties = ""
                self.IsOffscreen = offscreen
                self._children = list(children or [])

            def GetChildren(self):
                return list(self._children)

            def GetValuePattern(self):
                if not self._value:
                    return None

                class _VP:
                    Value = self._value

                return _VP()

        omnibox = _Node(
            name="Address bar",
            control_type="EditControl",
            rect=_Rect(100, 40, 1200, 75),
            automation_id="OmniboxViewViews",
            value="https://www.linkedin.com/feed/foryou/?highlightedUpdateUrn=urn%3Ali%3Aactivity%3A7538981316499906560",
        )
        # Exact Ryan Kelly [7] clamped post text container with [23], [24] 17px anchor, [26] hidden overflow
        p_visible = _Node(
            name="Apparently, if you post every day on LinkedIn and then suddenly go qui",
            control_type="TextControl",
            rect=_Rect(2402, 671, 3197, 730),
            offscreen=False,
        )
        ellipsis_anchor = _Node(
            name="",
            control_type="TextControl",
            rect=_Rect(2703, 701, 2720, 730),
            offscreen=False,
        )
        p_hidden_overflow = _Node(
            name="Unfortunately, my role as Director of Communications at Vantaca was",
            control_type="TextControl",
            rect=_Rect(2402, 761, 3129, 820),
            offscreen=True,
        )
        clamped_body = _Node(
            name="",
            control_type="GroupControl",
            rect=_Rect(2402, 670, 3192, 731),
            children=[p_visible, ellipsis_anchor, p_hidden_overflow],
        )
        first_feed_post = _Node(
            name="Feed postRyan Kelly  • 2ndCommunications",
            control_type="ListItemControl",
            rect=_Rect(2383, 563, 3211, 1842),
            children=[clamped_body],
        )
        second_post_body = _Node(
            name="",
            control_type="GroupControl",
            rect=_Rect(2402, 1950, 3192, 2010),
            children=[
                _Node(name="Second feed post text", control_type="TextControl", rect=_Rect(2402, 1951, 3192, 2009), offscreen=False),
                _Node(name="Overflow line", control_type="TextControl", rect=_Rect(2402, 2040, 3150, 2100), offscreen=True),
            ],
        )
        second_feed_post = _Node(
            name="Feed postBill Gates",
            control_type="ListItemControl",
            rect=_Rect(2383, 1854, 3211, 2080),
            children=[second_post_body],
        )
        primary = _Node(
            name="Primary content",
            control_type="GroupControl",
            rect=_Rect(2383, 245, 3211, 2087),
            children=[first_feed_post, second_feed_post],
        )
        doc = _Node(
            name="Feed | LinkedIn",
            control_type="DocumentControl",
            rect=_Rect(1922, 131, 3839, 2087),
            children=[primary],
        )
        win = _Node(
            name="Feed | LinkedIn - Google Chrome",
            control_type="WindowControl",
            rect=_Rect(1911, 0, 3849, 2097),
            children=[omnibox, doc],
        )
        root = _Node(children=[win])

        class _FakeAuto:
            def GetRootControl(self):
                return root

        snap = WindowsChromeMessagingUIA(_auto=_FakeAuto()).inspect_post_expansions()
        self.assertEqual(snap.page_kind, "post")
        self.assertEqual(len(snap.expand_buttons), 1)
        btn = snap.expand_buttons[0]
        self.assertEqual(btn.name, "… more")
        # Covers the 17px '...' anchor (2703..2720) + adjacent ' more' text (~2720..2776) on line 2 (y=702..729)
        self.assertGreaterEqual(btn.rect.left, 2703)
        self.assertLessEqual(btn.rect.right, 2785)
        self.assertGreaterEqual(btn.rect.top, 701)
        self.assertLessEqual(btn.rect.bottom, 730)

        # Once post expands (container taller / overflow offscreen=False), toggle disappears cleanly
        clamped_body.BoundingRectangle = _Rect(2402, 670, 3192, 1200)
        p_hidden_overflow.IsOffscreen = False
        snap_expanded = WindowsChromeMessagingUIA(_auto=_FakeAuto()).inspect_post_expansions()
        self.assertEqual(len(snap_expanded.expand_buttons), 0)

    def test_notification_walker_captures_list_once_per_view_and_skips_known_posts(self) -> None:
        list_rect = ScreenRect(500, 300, 1100, 1000)
        n1 = NotificationItem(
            index=0,
            title="Unread notification. Ryan Kelly mentioned you in a post 10m",
            rect=ScreenRect(500, 330, 1080, 450),
            target_rect=ScreenRect(520, 340, 1050, 440),
            is_unread=True,
            raw_name="Unread notification. Ryan Kelly mentioned you in a post 10m",
            is_mention_hint=True,
        )
        n2 = NotificationItem(
            index=1,
            title="Alice Smith mentioned you in a post 1h",
            rect=ScreenRect(500, 450, 1080, 570),
            target_rect=ScreenRect(520, 460, 1050, 560),
            is_unread=False,
            raw_name="Alice Smith mentioned you in a post 1h",
            is_mention_hint=True,
        )
        expand_btn = ExpandButton(name="… more", rect=ScreenRect(760, 410, 830, 435))

        class _CaptureNotifUI:
            def __init__(self) -> None:
                self.url = "https://www.linkedin.com/notifications/"
                self.expanded_current = False

            def focus_chrome_window(self) -> str:
                return "Notifications | LinkedIn - Google Chrome"

            def inspect_notifications(self, *, require_linkedin_host: bool = True) -> NotificationSnapshot:
                if is_linkedin_notifications_url(self.url):
                    return NotificationSnapshot(
                        window_title="Notifications | LinkedIn - Google Chrome",
                        items=(n1, n2),
                        list_rect=list_rect,
                        page_url=self.url,
                        page_kind="notifications",
                    )
                return NotificationSnapshot(
                    window_title="Feed | LinkedIn - Google Chrome",
                    items=(),
                    list_rect=None,
                    page_url=self.url,
                    page_kind=classify_linkedin_page(self.url),
                )

            def inspect_post_expansions(self) -> PostExpansionSnapshot:
                kind = classify_linkedin_page(self.url)
                btns = (expand_btn,) if (kind == "post" and not self.expanded_current) else ()
                return PostExpansionSnapshot(
                    window_title="Feed | LinkedIn - Google Chrome",
                    expand_buttons=btns,
                    page_url=self.url,
                    page_kind=kind,
                    content_rect=ScreenRect(550, 260, 1150, 950),
                )

        ui = _CaptureNotifUI()
        capture_events: list[tuple[str, str]] = []
        receipt_seq = 0

        class _MockNotifReceiver:
            def __init__(self) -> None:
                self._latest: CaptureReceipt | None = None

            def get_latest_capture(self) -> CaptureReceipt | None:
                return self._latest

            def get_known_captures(self, project=None) -> KnownCaptures:
                return KnownCaptures(
                    thread_ids=frozenset(),
                    titles=frozenset(),
                    activity_urns=frozenset({"urn:li:activity:2222222222"}),
                )

            def on_hotkey(self) -> None:
                nonlocal receipt_seq
                receipt_seq += 1
                if is_linkedin_notifications_url(ui.url):
                    capture_events.append(("notifications", ui.url))
                    self._latest = CaptureReceipt(
                        f"ncap-{receipt_seq}",
                        f"000{receipt_seq}.html",
                        f"/tmp/000{receipt_seq}.html",
                        "linkedin-notifications",
                        None,
                        "Notifications | LinkedIn",
                        0,
                        "2026-12-16T00:00:00Z",
                        notification_count=2,
                    )
                else:
                    capture_events.append(("post", ui.url))
                    self._latest = CaptureReceipt(
                        f"pcap-{receipt_seq}",
                        f"000{receipt_seq}.html",
                        f"/tmp/000{receipt_seq}.html",
                        "linkedin-post",
                        None,
                        "Feed | LinkedIn",
                        1,
                        "2026-12-16T00:00:01Z",
                        activity_urn="urn:li:activity:1111111111",
                    )

        receiver = _MockNotifReceiver()

        class _CaptureNotifInput(_FakeInput):
            def press_hotkey(self, chord: str) -> None:
                super().press_hotkey(chord)
                if chord == "ctrl+shift+y":
                    receiver.on_hotkey()
                elif chord == "alt+left":
                    ui.url = "https://www.linkedin.com/notifications/"
                    ui.expanded_current = False

            def click_left(self, hold_min_s: float = 0.055, hold_max_s: float = 0.125) -> None:
                super().click_left(hold_min_s, hold_max_s)
                cx, cy = self.cursor
                if is_linkedin_notifications_url(ui.url):
                    if n1.target_rect.left <= cx <= n1.target_rect.right and n1.target_rect.top <= cy <= n1.target_rect.bottom:
                        ui.url = "https://www.linkedin.com/feed/foryou/?highlightedUpdateUrn=urn%3Ali%3Aactivity%3A1111111111"
                    elif n2.target_rect.left <= cx <= n2.target_rect.right and n2.target_rect.top <= cy <= n2.target_rect.bottom:
                        ui.url = "https://www.linkedin.com/feed/foryou/?highlightedUpdateUrn=urn%3Ali%3Aactivity%3A2222222222"
                elif expand_btn.rect.left <= cx <= expand_btn.rect.right and expand_btn.rect.top <= cy <= expand_btn.rect.bottom:
                    ui.expanded_current = True

        ckpt_store = InMemoryCheckpointStore()
        clock = [0.0]
        walker = LinkedInNotificationWalker(
            ui=ui,
            input_backend=_CaptureNotifInput(),
            receiver=receiver,
            checkpoint_store=ckpt_store,
            config=NotificationWalkConfig(
                max_notifications=5,
                max_scrolls=0,
                min_delay_s=0.0,
                max_delay_s=0.0,
                post_dwell_min_s=0.0,
                post_dwell_max_s=0.0,
                wander_probability=0.0,
                skip_known=True,
            ),
            sleep_fn=lambda dt: clock.__setitem__(0, clock[0] + max(dt, 0.01)),
            monotonic_fn=lambda: clock[0],
            rng=random.Random(7),
        )
        summary = walker.run(log=lambda _: None)

        # Notification list captured once (NOT duplicated after alt+left), post #1 expanded+captured,
        # post #2 skipped because urn:li:activity:2222222222 is already known!
        self.assertEqual(summary.list_captured_count, 1)
        self.assertEqual(summary.visited_count, 1)
        self.assertEqual(summary.expanded_count, 1)
        self.assertEqual(summary.captured_count, 2)
        self.assertEqual(summary.skipped_known_count, 1)
        self.assertEqual(
            [evt[0] for evt in capture_events],
            ["notifications", "post"],
        )

        # Second sweep stops cleanly via checkpoint without opening any posts again
        walker2 = LinkedInNotificationWalker(
            ui=ui,
            input_backend=_CaptureNotifInput(),
            receiver=receiver,
            checkpoint_store=ckpt_store,
            config=NotificationWalkConfig(
                max_notifications=5,
                max_scrolls=0,
                seen_streak_limit=2,
                min_delay_s=0.0,
                max_delay_s=0.0,
                post_dwell_min_s=0.0,
                post_dwell_max_s=0.0,
                wander_probability=0.0,
                skip_known=True,
            ),
            sleep_fn=lambda dt: clock.__setitem__(0, clock[0] + max(dt, 0.01)),
            monotonic_fn=lambda: clock[0],
            rng=random.Random(7),
        )
        summary2 = walker2.run(log=lambda _: None)
        self.assertEqual(summary2.visited_count, 0)
        self.assertEqual(summary2.skipped_known_count, 2)
        self.assertEqual(summary2.stopped_reason, "seen_streak_limit")

    def test_no_capture_notifications_run_does_not_poison_checkpoint(self) -> None:
        item = NotificationItem(
            index=0,
            title="Lucas de Medeiros Henrique mentioned you in a post. 4h",
            rect=ScreenRect(2400, 390, 3000, 510),
            target_rect=ScreenRect(2574, 395, 2957, 502),
            is_unread=True,
            raw_name="Lucas de Medeiros Henrique mentioned you in a post. 4h",
            is_mention_hint=True,
        )

        class _MockUI:
            def __init__(self) -> None:
                self.url = "https://www.linkedin.com/notifications/"

            def focus_chrome_window(self) -> str:
                return "Notifications | LinkedIn - Google Chrome"

            def inspect_notifications(self, *, require_linkedin_host: bool = True) -> NotificationSnapshot:
                return NotificationSnapshot(
                    window_title="Notifications | LinkedIn - Google Chrome",
                    items=(item,) if is_linkedin_notifications_url(self.url) else (),
                    list_rect=ScreenRect(2400, 390, 3000, 510),
                    page_url=self.url,
                    page_kind="notifications" if is_linkedin_notifications_url(self.url) else "post",
                )

            def inspect_post_expansions(self) -> PostExpansionSnapshot:
                return PostExpansionSnapshot(
                    window_title="Feed | LinkedIn - Google Chrome",
                    expand_buttons=(),
                    page_url=self.url,
                    page_kind="notifications" if is_linkedin_notifications_url(self.url) else "post",
                )

        ui = _MockUI()

        class _Input(_FakeInput):
            def press_hotkey(self, chord: str) -> None:
                super().press_hotkey(chord)
                if chord == "alt+left":
                    ui.url = "https://www.linkedin.com/notifications/"

            def click_left(self, hold_min_s: float = 0.055, hold_max_s: float = 0.125) -> None:
                super().click_left(hold_min_s, hold_max_s)
                if is_linkedin_notifications_url(ui.url):
                    ui.url = "https://www.linkedin.com/feed/foryou/?highlightedUpdateUrn=urn%3Ali%3Aactivity%3A999"

        ckpt_store = InMemoryCheckpointStore()
        clock = [0.0]
        walker = LinkedInNotificationWalker(
            ui=ui,
            input_backend=_Input(),
            receiver=None,
            checkpoint_store=ckpt_store,
            config=NotificationWalkConfig(
                max_notifications=1,
                max_scrolls=0,
                min_delay_s=0.0,
                max_delay_s=0.0,
                post_dwell_min_s=0.0,
                post_dwell_max_s=0.0,
                wander_probability=0.0,
                capture_enabled=False,
                skip_known=True,
            ),
            sleep_fn=lambda dt: clock.__setitem__(0, clock[0] + max(dt, 0.01)),
            monotonic_fn=lambda: clock[0],
            rng=random.Random(3),
        )
        summary = walker.run(log=lambda _: None)
        self.assertEqual(summary.visited_count, 1)
        saved = ckpt_store.get(
            LinkedInNotificationWalker.PLATFORM_CONNECTION_ID,
            LinkedInNotificationWalker.RESOURCE_TYPE,
            LinkedInNotificationWalker.SCOPE_KEY,
        )
        self.assertIsNone(saved)

    def test_uia_expand_clicks_strictly_on_more_clear_of_preceding_link(self) -> None:
        from kass_collector_automation.mouse import pick_safe_target_point

        class _Rect:
            def __init__(self, left: int, top: int, right: int, bottom: int) -> None:
                self.left, self.top, self.right, self.bottom = left, top, right, bottom

        class _Node:
            def __init__(self, *, name="", control_type="PaneControl", rect=None, value="", automation_id="", offscreen=False, children=None):
                self.ClassName = "Chrome_WidgetWin_1" if control_type == "WindowControl" else "Pane"
                self.Name = name
                self.ControlTypeName = control_type
                self.BoundingRectangle = rect
                self._value = value
                self.AutomationId = automation_id
                self.AriaProperties = ""
                self.IsOffscreen = offscreen
                self._children = list(children or [])

            def GetChildren(self):
                return list(self._children)

            def GetValuePattern(self):
                if not self._value:
                    return None

                class _VP:
                    Value = self._value

                return _VP()

        omnibox = _Node(
            name="Address bar",
            control_type="EditControl",
            rect=_Rect(100, 40, 1200, 75),
            automation_id="OmniboxViewViews",
            value="https://www.linkedin.com/feed/update/urn:li:activity:999/",
        )

        # Case 1: Link ends immediately before a compound ButtonControl("… more") whose inner child is " more"
        link1 = _Node(
            name="https://lnkd.in/abc",
            control_type="HyperlinkControl",
            rect=_Rect(2402, 420, 2690, 448),
        )
        compound_more_btn = _Node(
            name="… more",
            control_type="ButtonControl",
            rect=_Rect(2688, 420, 2768, 448),
            children=[
                _Node(name="…", control_type="TextControl", rect=_Rect(2688, 420, 2714, 448)),
                _Node(name=" more", control_type="TextControl", rect=_Rect(2714, 420, 2768, 448)),
            ],
        )

        # Case 2: Link ends immediately before an inline TextControl("… more") with no separate inner "more" child
        link2 = _Node(
            name="Zack Kass",
            control_type="HyperlinkControl",
            rect=_Rect(2402, 620, 2560, 648),
        )
        inline_text_more = _Node(
            name="… more",
            control_type="TextControl",
            rect=_Rect(2558, 620, 2648, 648),
        )

        doc = _Node(
            name="Feed | LinkedIn",
            control_type="DocumentControl",
            rect=_Rect(1922, 131, 3839, 2087),
            children=[link1, compound_more_btn, link2, inline_text_more],
        )
        win = _Node(
            name="Feed | LinkedIn - Google Chrome",
            control_type="WindowControl",
            rect=_Rect(1911, 0, 3849, 2097),
            children=[omnibox, doc],
        )

        class _FakeAuto1:
            def GetRootControl(self):
                return _Node(children=[win])

        snap1 = WindowsChromeMessagingUIA(_auto=_FakeAuto1()).inspect_post_expansions()
        self.assertEqual(len(snap1.expand_buttons), 2)
        rng = random.Random(7)
        for _ in range(20):
            x1, _y1 = pick_safe_target_point(snap1.expand_buttons[0].rect, rng=rng)
            # Strictly inside " more" (2714..2768) and well clear of link1 (<=2690) and "…" (<=2714)
            self.assertGreaterEqual(x1, 2714)
            self.assertLessEqual(x1, 2768)

            x2, _y2 = pick_safe_target_point(snap1.expand_buttons[1].rect, rng=rng)
            # Strictly past link2 (<=2560) and past the ellipsis prefix (~2594+), on top of "more"
            self.assertGreater(x2, 2594)
            self.assertLessEqual(x2, 2648)

        # Case 3: Clamped SDUI post where a link sits right before the aria-hidden "…" node
        link3 = _Node(
            name="https://example.org/report",
            control_type="HyperlinkControl",
            rect=_Rect(2402, 702, 2704, 729),
        )
        ellipsis_anchor = _Node(
            name="…",
            control_type="TextControl",
            rect=_Rect(2702, 702, 2722, 729),
        )
        visible_text = _Node(
            name="Read more in",
            control_type="TextControl",
            rect=_Rect(2402, 671, 3180, 701),
        )
        overflow_text = _Node(
            name="Rest of post after more",
            control_type="TextControl",
            rect=_Rect(2402, 760, 3150, 820),
            offscreen=True,
        )
        clamped_body = _Node(
            name="",
            control_type="GroupControl",
            rect=_Rect(2402, 670, 3192, 731),
            children=[visible_text, link3, ellipsis_anchor, overflow_text],
        )
        post_item = _Node(
            name="Feed postAlice",
            control_type="ListItemControl",
            rect=_Rect(2383, 563, 3211, 1842),
            children=[clamped_body],
        )
        primary = _Node(
            name="Primary content",
            control_type="GroupControl",
            rect=_Rect(2383, 245, 3211, 2087),
            children=[post_item],
        )
        doc2 = _Node(
            name="Feed | LinkedIn",
            control_type="DocumentControl",
            rect=_Rect(1922, 131, 3839, 2087),
            children=[primary],
        )
        win2 = _Node(
            name="Feed | LinkedIn - Google Chrome",
            control_type="WindowControl",
            rect=_Rect(1911, 0, 3849, 2097),
            children=[omnibox, doc2],
        )

        class _FakeAuto2:
            def GetRootControl(self):
                return _Node(children=[win2])

        snap2 = WindowsChromeMessagingUIA(_auto=_FakeAuto2()).inspect_post_expansions()
        self.assertEqual(len(snap2.expand_buttons), 1)
        for _ in range(20):
            x3, _y3 = pick_safe_target_point(snap2.expand_buttons[0].rect, rng=rng)
            self.assertGreater(x3, 2722)  # Strictly right of both link3 (..2704) and ellipsis (..2722)
            self.assertLessEqual(x3, 2782)

    def test_ensure_utf8_stdio_prevents_cp1252_unicode_encode_error(self) -> None:
        import io
        import sys
        from unittest import mock

        from kass_collector_automation.checkpoint import ensure_utf8_stdio

        buf = io.BytesIO()
        cp1252_out = io.TextIOWrapper(buf, encoding="cp1252", errors="strict")
        err_buf = io.BytesIO()
        cp1252_err = io.TextIOWrapper(err_buf, encoding="cp1252", errors="strict")

        with mock.patch.object(sys, "stdout", cp1252_out), mock.patch.object(sys, "stderr", cp1252_err):
            ensure_utf8_stdio()
            print("Already captured '🧚🏻‍♂️ Eva Bandelj 🚀'", file=sys.stdout, flush=True)
            print("Notification '📚 Roddy’s Reading'", file=sys.stderr, flush=True)

        self.assertIn("Eva Bandelj", buf.getvalue().decode("utf-8"))
        self.assertIn("Reading", err_buf.getvalue().decode("utf-8"))

    def test_skip_paths_perform_no_dwell_sleeps(self) -> None:
        # 1) LinkedInConversationWalker.sync_uncaptured: fingerprint skip + known-thread skip -> 0 dwell sleeps
        row1 = ConversationRow(
            index=0,
            title="Already Cached Thread",
            is_active=False,
            rect=ScreenRect(100, 200, 400, 270),
            raw_name="Already Cached Thread",
        )
        row2 = ConversationRow(
            index=1,
            title="Known In Receiver DB",
            is_active=False,
            rect=ScreenRect(100, 280, 400, 350),
            raw_name="Known In Receiver DB",
        )
        list_rect = ScreenRect(90, 180, 420, 800)

        class _ConvSkipUI:
            def __init__(self) -> None:
                self.url = "https://www.linkedin.com/messaging/thread/old-active/"
                self.active_idx = None

            def focus_chrome_window(self) -> str:
                return "Messaging | LinkedIn - Google Chrome"

            def inspect_messaging(self, *, require_messaging_path: bool = True) -> MessagingSnapshot:
                rows = (
                    ConversationRow(row1.index, row1.title, self.active_idx == 0, row1.rect, row1.raw_name),
                    ConversationRow(row2.index, row2.title, self.active_idx == 1, row2.rect, row2.raw_name),
                )
                return MessagingSnapshot(
                    window_title="Messaging | LinkedIn - Google Chrome",
                    rows=rows,
                    active_index=self.active_idx,
                    list_rect=list_rect,
                    page_url=self.url,
                    filters=(FilterControl("Focused", "focused", ScreenRect(100, 120, 190, 155), is_selected=True),),
                )

        conv_ui = _ConvSkipUI()

        class _ConvSkipInput(_FakeInput):
            def click_left(self, hold_min_s: float = 0.055, hold_max_s: float = 0.125) -> None:
                super().click_left(hold_min_s, hold_max_s)
                cx, cy = self.cursor
                if row2.rect.left <= cx <= row2.rect.right and row2.rect.top <= cy <= row2.rect.bottom:
                    conv_ui.active_idx = 1
                    conv_ui.url = "https://www.linkedin.com/messaging/thread/tid-known-db/"

        class _ConvSkipReceiver:
            def get_latest_capture(self):
                return None

            def get_known_captures(self, project=None) -> KnownCaptures:
                return KnownCaptures(thread_ids=frozenset({"tid-known-db"}), titles=frozenset())

        conv_ckpt = InMemoryCheckpointStore()
        conv_ckpt.save(
            SyncCheckpoint(
                platform_connection_id="linkedin-chrome-default",
                resource_type="conversation",
                scope_key=LinkedInConversationWalker.SCOPE_KEY,
                checkpoint_data={
                    "seen_thread_ids": ["tid-cached"],
                    "seen_fingerprints": [normalize_row_fingerprint(row1.title)],
                },
            )
        )
        conv_sleeps: list[float] = []
        conv_clock = [0.0]

        def _conv_sleep(dt: float) -> None:
            conv_sleeps.append(dt)
            conv_clock[0] += max(dt, 0.01)

        conv_walker = LinkedInConversationWalker(
            ui=conv_ui,
            input_backend=_ConvSkipInput(),
            receiver=_ConvSkipReceiver(),
            checkpoint_store=conv_ckpt,
            config=WalkConfig(
                max_conversations=10,
                filters=("Focused",),
                min_delay_s=5.0,
                max_delay_s=8.0,
                max_scroll_attempts=0,
                max_stagnant_scrolls_per_filter=1,
                wander_probability=0.0,
                skip_known_threads=True,
                seen_streak_limit=2,
            ),
            sleep_fn=_conv_sleep,
            monotonic_fn=lambda: conv_clock[0],
            rng=random.Random(1),
        )
        conv_summary = conv_walker.sync_uncaptured(log=lambda _: None)
        self.assertEqual(conv_summary.captured_count, 0)
        self.assertEqual(conv_summary.skipped_count, 2)
        self.assertFalse(any(dt >= 4.0 for dt in conv_sleeps), f"Unexpected dwell sleep on skip: {conv_sleeps}")

        # 2) LinkedInNotificationWalker.run: already_known_dest -> 0 post_dwell and 0 min_delay..max_delay sleeps
        notif_item = NotificationItem(
            index=0,
            title="Alice mentioned you in a post 5m",
            rect=ScreenRect(500, 340, 1080, 440),
            target_rect=ScreenRect(520, 350, 1050, 430),
            is_unread=True,
            raw_name="Alice mentioned you in a post 5m",
            is_mention_hint=True,
        )
        notif_list_rect = ScreenRect(500, 300, 1100, 1000)

        class _NotifSkipUI:
            def __init__(self) -> None:
                self.url = "https://www.linkedin.com/notifications/"

            def focus_chrome_window(self) -> str:
                return "Notifications | LinkedIn - Google Chrome"

            def inspect_notifications(self, *, require_linkedin_host: bool = True) -> NotificationSnapshot:
                return NotificationSnapshot(
                    window_title="Notifications | LinkedIn - Google Chrome",
                    items=(notif_item,) if is_linkedin_notifications_url(self.url) else (),
                    list_rect=notif_list_rect if is_linkedin_notifications_url(self.url) else None,
                    page_url=self.url,
                    page_kind=classify_linkedin_page(self.url),
                )

            def inspect_post_expansions(self) -> PostExpansionSnapshot:
                return PostExpansionSnapshot(
                    window_title="Feed | LinkedIn - Google Chrome",
                    expand_buttons=(),
                    page_url=self.url,
                    page_kind=classify_linkedin_page(self.url),
                    content_rect=ScreenRect(550, 260, 1150, 950),
                )

        notif_ui = _NotifSkipUI()

        class _NotifSkipInput(_FakeInput):
            def press_hotkey(self, chord: str) -> None:
                super().press_hotkey(chord)
                if chord == "alt+left":
                    notif_ui.url = "https://www.linkedin.com/notifications/"

            def click_left(self, hold_min_s: float = 0.055, hold_max_s: float = 0.125) -> None:
                super().click_left(hold_min_s, hold_max_s)
                if is_linkedin_notifications_url(notif_ui.url):
                    notif_ui.url = "https://www.linkedin.com/feed/update/urn:li:activity:7777777/"

        class _NotifSkipReceiver:
            def get_latest_capture(self):
                return None

            def get_known_captures(self, project=None) -> KnownCaptures:
                return KnownCaptures(
                    thread_ids=frozenset(),
                    titles=frozenset(),
                    activity_urns=frozenset({"urn:li:activity:7777777"}),
                )

        notif_sleeps: list[float] = []
        notif_clock = [0.0]

        def _notif_sleep(dt: float) -> None:
            notif_sleeps.append(dt)
            notif_clock[0] += max(dt, 0.01)

        notif_walker = LinkedInNotificationWalker(
            ui=notif_ui,
            input_backend=_NotifSkipInput(),
            receiver=_NotifSkipReceiver(),
            checkpoint_store=InMemoryCheckpointStore(),
            config=NotificationWalkConfig(
                max_notifications=5,
                max_scrolls=0,
                min_delay_s=4.0,
                max_delay_s=6.0,
                post_dwell_min_s=2.0,
                post_dwell_max_s=3.5,
                wander_probability=0.0,
                capture_enabled=False,
                skip_known=True,
                seen_streak_limit=5,
            ),
            sleep_fn=_notif_sleep,
            monotonic_fn=lambda: notif_clock[0],
            rng=random.Random(2),
        )
        notif_summary = notif_walker.run(log=lambda _: None)
        self.assertEqual(notif_summary.visited_count, 0)
        self.assertEqual(notif_summary.skipped_known_count, 1)
        self.assertFalse(any(dt >= 2.0 for dt in notif_sleeps), f"Unexpected dwell sleep on skip: {notif_sleeps}")


if __name__ == "__main__":
    unittest.main()
