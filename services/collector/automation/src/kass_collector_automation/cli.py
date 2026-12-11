#!/usr/bin/env python3
"""CLI for driving real Google Chrome on Windows to capture LinkedIn conversations."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import sys

from kass_contracts import load_repo_env
from kass_collector_automation.checkpoint import JsonFileCheckpointStore
from kass_collector_automation.linkedin_walker import LinkedInConversationWalker, WalkConfig
from kass_collector_automation.mouse import FailsafeAbortError, Win32InputBackend, pick_safe_target_point
from kass_collector_automation.receiver_client import HttpReceiverClient
from kass_collector_automation.windows_chrome_uia import WindowsChromeMessagingUIA


DEFAULT_CHECKPOINT_FILE = (
    Path.home() / ".kass-collector" / "linkedin-messaging-checkpoints.json"
)


def main(argv: list[str] | None = None) -> int:
    load_repo_env()
    parser = argparse.ArgumentParser(
        description=(
            "Walk LinkedIn Messaging in a live Windows Google Chrome window using Windows UIA "
            "and humanized native Win32 mouse input, triggering the extension capture shortcut."
        )
    )
    parser.add_argument(
        "--receiver-url",
        default=os.environ.get("CAPTURE_RECEIVER_URL", "http://127.0.0.1:8787"),
        help="Base URL of the capture receiver (default: http://127.0.0.1:8787)",
    )
    parser.add_argument(
        "--api-key",
        default=os.environ.get("CAPTURE_API_KEY", ""),
        help="Optional CAPTURE_API_KEY matching the receiver",
    )
    parser.add_argument(
        "--max-conversations",
        type=int,
        default=10,
        help="Maximum conversations to capture in one run (default: 10)",
    )
    parser.add_argument(
        "--min-delay",
        type=float,
        default=4.0,
        help="Minimum randomized dwell seconds between conversations (default: 4.0)",
    )
    parser.add_argument(
        "--max-delay",
        type=float,
        default=9.0,
        help="Maximum randomized dwell seconds between conversations (default: 9.0)",
    )
    parser.add_argument(
        "--hotkey",
        default="ctrl+shift+y",
        help="Extension keyboard shortcut to trigger conversation capture (default: ctrl+shift+y)",
    )
    parser.add_argument(
        "--checkpoint-file",
        type=Path,
        default=DEFAULT_CHECKPOINT_FILE,
        help=f"Path to persistent SyncCheckpoint JSON file (default: {DEFAULT_CHECKPOINT_FILE})",
    )
    parser.add_argument(
        "--stop-on-seen",
        action="store_true",
        help="Stop automatically when encountering a thread ID already recorded in SyncCheckpoint",
    )
    parser.add_argument(
        "--resume",
        action="store_true",
        help="Scroll the sidebar down to the last checkpointed conversation and continue from the next uncaptured row",
    )
    parser.add_argument(
        "--resume-target",
        default="",
        help="Optional name/snippet to scroll down to before capturing (implies --resume)",
    )
    parser.add_argument(
        "--max-resume-scrolls",
        type=int,
        default=80,
        help="Maximum sidebar scroll steps while searching for the --resume target (default: 80)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Inspect Chrome UIA tree and print visible conversation rows + target coordinates without clicking",
    )
    args = parser.parse_args(argv)

    if args.min_delay < 0 or args.max_delay < args.min_delay:
        print("Error: --min-delay must be >= 0 and <= --max-delay.", file=sys.stderr)
        return 1

    try:
        ui = WindowsChromeMessagingUIA()
    except RuntimeError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    if args.dry_run:
        title = ui.focus_chrome_window()
        snap = ui.inspect_messaging()
        print(f"Window: {title}")
        print(f"Page URL: {snap.page_url or '<unavailable>'}")
        if snap.safety_stop_reason:
            print(f"SAFETY STOP ({snap.safety_stop_reason}): {snap.safety_stop_detail}")
            return 3
        print(f"Visible conversation rows: {len(snap.rows)}")
        for row in snap.rows:
            marker = "*" if row.is_active else " "
            pt = pick_safe_target_point(row.rect)
            print(
                f"  [{marker}] #{row.index}: {row.title[:70]} "
                f"(rect={row.rect.left},{row.rect.top}..{row.rect.right},{row.rect.bottom} -> target={pt})"
            )
        if snap.active_index is not None and snap.active_index + 1 < len(snap.rows):
            nxt = snap.rows[snap.active_index + 1]
            print(f"Next conversation to click: #{nxt.index} '{nxt.title[:70]}'")
        else:
            print("Active conversation not identified or at bottom of visible rows.")
        if not snap.rows:
            print("\nDiagnostics:")
            for line in ui.inspect_diagnostics():
                print(f"  {line}")
        return 0

    input_backend = Win32InputBackend(failsafe=True)
    receiver = HttpReceiverClient(args.receiver_url, api_key=args.api_key)
    store = JsonFileCheckpointStore(args.checkpoint_file)
    config = WalkConfig(
        max_conversations=args.max_conversations,
        min_delay_s=args.min_delay,
        max_delay_s=args.max_delay,
        hotkey=args.hotkey,
        stop_on_seen=args.stop_on_seen,
        resume_from_checkpoint=bool(args.resume or args.resume_target),
        resume_target=args.resume_target,
        max_resume_scrolls=args.max_resume_scrolls,
    )

    walker = LinkedInConversationWalker(
        ui=ui,
        input_backend=input_backend,
        receiver=receiver,
        checkpoint_store=store,
        config=config,
    )

    print("Starting LinkedIn conversation walk. Move cursor to top-left corner or press Ctrl+C to abort.")
    try:
        summary = walker.run()
        print(
            f"Finished: captured {summary.captured_count} conversation(s) "
            f"(reason={summary.stopped_reason})."
        )
        if summary.stopped_reason in {"navigated_away_from_messaging", "captcha_detected"}:
            return 3
        return 0
    except FailsafeAbortError as exc:
        print(f"\nAborted safely: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\nInterrupted by user.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
