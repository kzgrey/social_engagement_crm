#!/usr/bin/env python3
"""CLI for driving real Google Chrome on Windows through LinkedIn Notifications & post expansion."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import sys

from kass_contracts import load_repo_env
from kass_collector_automation.checkpoint import JsonFileCheckpointStore, ensure_utf8_stdio
from kass_collector_automation.mouse import FailsafeAbortError, Win32InputBackend, pick_safe_target_point
from kass_collector_automation.notifications_walker import (
    DEFAULT_NOTIFICATIONS_URL,
    LinkedInNotificationWalker,
    NotificationWalkConfig,
)
from kass_collector_automation.receiver_client import HttpReceiverClient
from kass_collector_automation.windows_chrome_uia import (
    WindowsChromeMessagingUIA,
    is_linkedin_notifications_url,
)


def main(argv: list[str] | None = None) -> int:
    ensure_utf8_stdio()
    load_repo_env()
    parser = argparse.ArgumentParser(
        description=(
            "Navigate Chrome to LinkedIn Notifications using native Win32 mouse/keyboard input, "
            "click each notification in order, expand truncated LinkedIn post contents, and "
            "navigate back to Notifications before advancing."
        )
    )
    parser.add_argument(
        "--notifications-url",
        default=DEFAULT_NOTIFICATIONS_URL,
        help=f"Target LinkedIn Notifications URL (default: {DEFAULT_NOTIFICATIONS_URL})",
    )
    parser.add_argument(
        "--filter",
        default="",
        help="Optional notification filter pill to select (e.g. Mentions, 'My posts', All)",
    )
    parser.add_argument(
        "--mentions-only",
        action="store_true",
        help="Skip notification cards whose visible text does not indicate an @mention/tag",
    )
    parser.add_argument(
        "--max-notifications",
        type=int,
        default=10,
        help="Maximum notifications to open in one run (default: 10)",
    )
    parser.add_argument(
        "--min-delay",
        type=float,
        default=2.5,
        help="Minimum randomized dwell seconds between notifications (default: 2.5)",
    )
    parser.add_argument(
        "--max-delay",
        type=float,
        default=5.5,
        help="Maximum randomized dwell seconds between notifications (default: 5.5)",
    )
    parser.add_argument(
        "--post-dwell-min",
        type=float,
        default=1.5,
        help="Minimum seconds to dwell after opening/expanding a post before navigating back (default: 1.5)",
    )
    parser.add_argument(
        "--post-dwell-max",
        type=float,
        default=3.5,
        help="Maximum seconds to dwell after opening/expanding a post before navigating back (default: 3.5)",
    )
    parser.add_argument(
        "--force-navigate",
        action="store_true",
        help="Always re-navigate to --notifications-url via Ctrl+L even if already on /notifications",
    )
    parser.add_argument(
        "--no-capture",
        action="store_true",
        help="Walk and expand notifications/posts without triggering the browser extension capture shortcut",
    )
    parser.add_argument(
        "--receiver-url",
        default=os.environ.get("CAPTURE_RECEIVER_URL", "http://127.0.0.1:8787"),
        help="Capture receiver base URL (default: http://127.0.0.1:8787)",
    )
    parser.add_argument(
        "--api-key",
        default=os.environ.get("CAPTURE_API_KEY", ""),
        help="Optional receiver X-API-Key header",
    )
    parser.add_argument(
        "--project",
        default=os.environ.get("KASS_PROJECT", ""),
        help="Optional project filter when checking GET /captures/known",
    )
    parser.add_argument(
        "--no-skip-known",
        action="store_true",
        help="Re-capture notifications/posts even if they are already in the receiver or checkpoint file",
    )
    parser.add_argument(
        "--seen-streak-limit",
        type=int,
        default=0,
        help="Stop after N consecutive already-captured notifications (0 disables early stop; default: 0)",
    )
    parser.add_argument(
        "--checkpoint-file",
        default=str(Path.home() / ".kass-collector" / "notifications-checkpoint.json"),
        help="Local JSON file storing captured notification fingerprints across runs",
    )
    parser.add_argument(
        "--expand-scrolls",
        type=int,
        default=0,
        help="Optional downward wheel scrolls on destination post pages while hunting for 'see more' (default: 0)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Inspect Chrome UIA tree and print visible notification cards, filter pills, and expand buttons without input",
    )
    parser.add_argument(
        "--diagnostics",
        action="store_true",
        help="With --dry-run, also print raw UIA node diagnostics for Notifications or the active Post page",
    )
    args = parser.parse_args(argv)

    if args.min_delay < 0 or args.max_delay < args.min_delay:
        print("Error: --min-delay must be >= 0 and <= --max-delay.", file=sys.stderr)
        return 1
    if args.post_dwell_min < 0 or args.post_dwell_max < args.post_dwell_min:
        print("Error: --post-dwell-min must be >= 0 and <= --post-dwell-max.", file=sys.stderr)
        return 1

    try:
        ui = WindowsChromeMessagingUIA()
    except RuntimeError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    if args.dry_run:
        title = ui.focus_chrome_window()
        snap = ui.inspect_notifications(require_linkedin_host=False)
        print(f"Window: {title}")
        print(f"Page URL: {snap.page_url or '<unavailable>'} (kind={snap.page_kind})")
        if snap.safety_stop_reason:
            print(f"SAFETY STOP ({snap.safety_stop_reason}): {snap.safety_stop_detail}")
            return 3
        if is_linkedin_notifications_url(snap.page_url or ""):
            if snap.filters:
                filter_desc = ", ".join(
                    f"{f.name}{'*' if f.is_selected else ''}" for f in snap.filters
                )
                print(f"Visible notification filters: {filter_desc}")
            else:
                print("Visible notification filters: none")
            print(f"Visible notification items: {len(snap.items)}")
            for item in snap.items:
                pt = pick_safe_target_point(item.target_rect)
                flags = []
                if item.is_unread:
                    flags.append("UNREAD")
                if item.is_mention_hint:
                    flags.append("MENTION")
                flag_str = f" [{','.join(flags)}]" if flags else ""
                print(
                    f"  #{item.index}{flag_str}: {item.title[:75]} "
                    f"(target_rect={item.target_rect.left},{item.target_rect.top}..{item.target_rect.right},{item.target_rect.bottom} -> target={pt})"
                )
            if args.diagnostics or not snap.items:
                print("\nNotification Diagnostics:")
                for line in ui.inspect_notification_diagnostics():
                    print(f"  {line}")
        else:
            post_snap = ui.inspect_post_expansions()
            print(f"Visible expand controls: {len(post_snap.expand_buttons)}")
            for btn in post_snap.expand_buttons:
                pt = pick_safe_target_point(btn.rect)
                print(
                    f"  '{btn.name}' (rect={btn.rect.left},{btn.rect.top}..{btn.rect.right},{btn.rect.bottom} -> target={pt})"
                )
            if args.diagnostics or not post_snap.expand_buttons:
                print("\nPost Diagnostics:")
                for line in ui.inspect_post_diagnostics():
                    print(f"  {line}")
        return 0

    input_backend = Win32InputBackend(failsafe=True)
    receiver = (
        None
        if args.no_capture
        else HttpReceiverClient(
            base_url=args.receiver_url,
            api_key=args.api_key,
        )
    )
    checkpoint_store = JsonFileCheckpointStore(Path(args.checkpoint_file))
    config = NotificationWalkConfig(
        notifications_url=args.notifications_url,
        notification_filter=args.filter,
        mentions_only=args.mentions_only,
        max_notifications=max(0, args.max_notifications),
        min_delay_s=args.min_delay,
        max_delay_s=args.max_delay,
        post_dwell_min_s=args.post_dwell_min,
        post_dwell_max_s=args.post_dwell_max,
        expand_scroll_attempts=max(0, args.expand_scrolls),
        force_navigate=args.force_navigate,
        capture_enabled=not args.no_capture,
        skip_known=not args.no_skip_known,
        seen_streak_limit=max(0, args.seen_streak_limit),
        project=args.project.strip() or None,
    )
    walker = LinkedInNotificationWalker(
        ui=ui,
        input_backend=input_backend,
        receiver=receiver,
        checkpoint_store=checkpoint_store,
        config=config,
    )

    print("Starting LinkedIn notification walk. Move cursor to top-left corner or press Ctrl+C to abort.")
    try:
        summary = walker.run()
        print(
            f"Finished notifications walk: opened {summary.visited_count} notification(s), "
            f"expanded {summary.expanded_count} truncated control(s), "
            f"captured {summary.captured_count} payload(s) (lists={summary.list_captured_count}), "
            f"skipped {summary.skipped_known_count} known item(s) "
            f"(reason={summary.stopped_reason})."
        )
        if summary.stopped_reason in {"navigated_away_from_linkedin", "captcha_detected"}:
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
