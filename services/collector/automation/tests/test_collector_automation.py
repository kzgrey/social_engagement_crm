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
from kass_collector_automation.receiver_client import CaptureReceipt
from kass_collector_automation.windows_chrome_uia import (
    ConversationRow,
    MessagingSnapshot,
    WindowsChromeMessagingUIA,
    clean_conversation_row_title,
    is_linkedin_messaging_url,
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


if __name__ == "__main__":
    unittest.main()
