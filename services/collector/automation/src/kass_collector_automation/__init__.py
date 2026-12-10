from __future__ import annotations

from kass_collector_automation.checkpoint import (
    CheckpointStore,
    InMemoryCheckpointStore,
    JsonFileCheckpointStore,
    emit_with_checkpoint,
)
from kass_collector_automation.linkedin_walker import (
    LinkedInConversationWalker,
    WalkConfig,
    WalkSummary,
    normalize_row_fingerprint,
)
from kass_collector_automation.mouse import (
    FailsafeAbortError,
    InputBackend,
    MouseStep,
    ScreenRect,
    generate_human_path,
    parse_hotkey,
    pick_random_screen_point,
    pick_safe_target_point,
)

from kass_collector_automation.windows_chrome_uia import (
    ConversationRow,
    MessagingSnapshot,
    WindowsChromeMessagingUIA,
    is_linkedin_messaging_url,
)

__all__ = [
    "CheckpointStore",
    "ConversationRow",
    "FailsafeAbortError",
    "InMemoryCheckpointStore",
    "InputBackend",
    "JsonFileCheckpointStore",
    "LinkedInConversationWalker",
    "MessagingSnapshot",
    "MouseStep",
    "ScreenRect",
    "WalkConfig",
    "WalkSummary",
    "WindowsChromeMessagingUIA",
    "emit_with_checkpoint",
    "generate_human_path",
    "is_linkedin_messaging_url",
    "normalize_row_fingerprint",
    "parse_hotkey",
    "pick_random_screen_point",
    "pick_safe_target_point",
]
