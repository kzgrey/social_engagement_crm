# Collector Automation — Windows Chrome Conversation Walker

OS-level Windows automation (`kass_collector_automation`) that walks LinkedIn Messaging inside your **real, already-signed-in Google Chrome (`chrome.exe`) window**—without launching Playwright Chromium, enabling Chrome DevTools debugging flags, or injecting synthetic click scripts into LinkedIn's DOM—and coordinates with the **Kass Page Menu** Chrome extension and **Capture Receiver** (`services/collector/receiver/`) to persist each conversation sequentially.

## Architecture & Detection-Minimization Design

LinkedIn Messaging loads an embedded `interop-iframe` that runs Google reCAPTCHA Enterprise (`frame-961`) and monitors synthetic (`isTrusted === false`) DOM events. To keep automation indistinguishable from normal desktop browsing while automating the repetitive capture-and-advance loop:

```
┌─────────────────────────────────────────────────────────────────────────┐
│ Windows Desktop (Native User Session)                                   │
│                                                                         │
│  ┌────────────────────────────────────┐    1. Inspect row bounds &      │
│  │ Google Chrome (chrome.exe)         │       active marker via UIA     │
│  │  • Real user profile & session     │◄───────────────────────────┐    │
│  │  • LinkedIn Messaging open         │                            │    │
│  │  • Extension shortcut Ctrl+Shift+Y │    2. Win32 SendInput      │    │
│  └──────────────┬─────────────────────┘       Ctrl+Shift+Y /       │    │
│                 │ POST /capture               Bezier mouse + click │    │
│                 │ (full HTML + .capture.json)      ▲               │    │
│                 ▼                                  │               │    │
│  ┌────────────────────────────────────┐    3. Poll │               │    │
│  │ Capture Receiver (127.0.0.1:8787)  │◄───────────┴───────────────┴──┐ │
│  │  • Saves 0001.html + sidecars      │   GET /captures/latest        │ │
│  │  • Tracks latestCapture summary    │                               │ │
│  └────────────────────────────────────┘   ┌───────────────────────────┴┐│
│                                           │ kass-walk-linkedin (Python)││
│                                           │  • WindowsChromeMessagingUIA│
│                                           │  • Win32InputBackend       ││
│                                           │  • LinkedInConversationWalker
│                                           │  • JsonFileCheckpointStore ││
│                                           └────────────────────────────┘│
└─────────────────────────────────────────────────────────────────────────┘
```

### How Each Component Cooperates

1. **Silent Extension Shortcut (`chrome.commands`)**
   - [`manifest.json`](../browser-extension/manifest.json) defines the single smart-capture command `capture-linkedin-conversation` (default `Ctrl+Shift+Y` on Windows/Linux, `Command+Shift+Y` on macOS).
   - [`service-worker.js`](../browser-extension/background/service-worker.js) handles `chrome.commands.onCommand` by calling `executeSmartCapture(activeTab.id)`, which dynamically selects scoped conversation capture (`/messaging/...`), notification extraction (`/notifications/...`), highlighted post & `@mentions` capture (`/feed/foryou/?highlightedUpdateUrn=...`, `/feed/update/`, `/posts/`, `/pulse/`), or full-page DOM fallback based on URL and DOM probe results, flashing the toolbar badge (`OK` / `ERR`) **without injecting any confirmation toast into the page DOM**.
2. **UI Discovery via Windows UI Automation (`WindowsChromeMessagingUIA`)**
   - Attaches to the live `Chrome_WidgetWin_1` window (skipping DevTools windows) and walks its `DocumentControl` accessibility tree.
   - Identifies visible conversation rows by LinkedIn's accessibility text marker (`. Press return to go to conversation details`), identifies the currently active thread via `. Active conversation`, and records DPI-aware physical `ScreenRect` coordinates plus the combined sidebar `list_rect`.
3. **Humanized OS Input (`Win32InputBackend`)**
   - Uses Per-Monitor DPI Awareness v2 (`SetProcessDpiAwarenessContext(-4)`) and Win32 `SendInput` with multi-monitor virtual-desktop coordinates (`MOUSEEVENTF_VIRTUALDESK | MOUSEEVENTF_ABSOLUTE`).
   - `pick_safe_target_point()` aims inside the middle band (`30%–72%` X, `28%–72%` Y) of a conversation row so clicks avoid the left selection checkbox/avatar and right-side overflow menu.
   - `generate_human_path()` moves the OS cursor along a randomized cubic-Bezier arc with inconsistent human velocity (skewed acceleration, tempo drift, and occasional micro-hesitations) and endpoint-tapered Gaussian jitter, followed by a physical mouse press/release (`55–125 ms`) that produces `isTrusted === true` events in Chrome. On ~20% of conversations, the cursor also moves to `0–3` random screen points via `pick_random_screen_point()` before advancing to the next thread.
   - **Scrolling past occluded rows:** Because LinkedIn virtualizes bottom rows (`msg-conversation-card--occluded`) until scrolled into view, when the active conversation reaches the bottom of the visible list, the walker moves into `list_rect` and sends native `MOUSEEVENTF_WHEEL` ticks (`-4` per attempt, up to `3` attempts) to reveal the next thread before clicking.
4. **Receiver Confirmation & `SyncCheckpoint` Resumability**
   - `HttpReceiverClient` polls `GET /captures/latest` until a new capture ID confirms the extension's `POST /capture` completed and was durably saved to disk.
   - `JsonFileCheckpointStore` saves a canonical `SyncCheckpoint` (default `~/.kass-collector/linkedin-messaging-checkpoints.json`) tracking `last_thread_id` and up to 250 `seen_thread_ids`. Passing `--stop-on-seen` halts cleanly as soon as an incremental walk hits a previously captured thread.
5. **Physical & Navigation Safety Stops**
   - Move your physical mouse into the **top-left corner (`x <= 5, y <= 5`)** of the primary display at any time to trigger `FailsafeAbortError` and abort immediately (or press `Ctrl+C`).
   - **URL Path Guard (`navigated_away_from_messaging`):** Reads Chrome's toolbar Omnibox URL (with window/document title fallback) before each capture and during transitions; aborts automatically if Chrome leaves `linkedin.com/messaging/...` (e.g., `/feed/`, `/checkpoint/challenge/`, login).
   - **Visible CAPTCHA Iframe Guard (`captcha_detected`):** Scans UIA `DocumentControl` frames (and in-browser `probePageContext` across frames) for a visibly sized (`>= 120×120 px` UIA / `>= 100×80 px` DOM) CAPTCHA/challenge iframe (`reCAPTCHA`, `hCaptcha`, `Arkose`/`FunCaptcha`, `Turnstile`, `Security Verification`), ignoring LinkedIn's hidden `0×0` background reCAPTCHA Enterprise anchor frame.

---

## Windows Setup Guide

### Prerequisites

- **Google Chrome on Windows** (standard desktop installation—not Playwright's Chromium).
- **Python 3.11+** installed natively on **Windows** (with `python` in your Windows `PATH`).
  > **Important:** Run `.\scripts\walk-linkedin-conversations.ps1` from **Windows PowerShell** on the Windows host, **not** inside WSL Linux. Windows UI Automation and Win32 `SendInput` must execute in the same Windows desktop session as `chrome.exe`.
- **Docker Desktop / Node.js** running the Capture Receiver so `http://127.0.0.1:8787` is reachable from Windows PowerShell.

### 1. Start (or Rebuild) the Stack & Capture Receiver

From the repository root in Windows PowerShell (use `-Build` if upgrading from an older image so `GET /captures/latest` is live):

```powershell
.\scripts\restart.ps1 -Build
.\scripts\status.ps1
```

Confirm `http://127.0.0.1:8787/captures/latest` returns HTTP `200` (with `capture: null` before your first capture, or HTTP `401` if you configured `CAPTURE_API_KEY`).

### 2. Reload the Chrome Extension & Verify the Shortcut

1. Open `chrome://extensions` in your Windows Chrome window.
2. Enable **Developer mode** and click **Load unpacked** targeting `<repo>\services\collector\browser-extension` (or click the **Reload** icon on **Kass Page Menu** if already loaded).
3. Open `chrome://extensions/shortcuts` and verify **Kass Page Menu -> Capture the currently active LinkedIn conversation** is bound to `Ctrl+Shift+Y`.
   - If another application or extension claims `Ctrl+Shift+Y`, reassign it in `chrome://extensions/shortcuts` (for example to `Ctrl+Shift+U`) and pass `--hotkey ctrl+shift+u` to the walker.

### 3. Install Python Dependencies on Windows

Run the setup script from the repository root in Windows PowerShell (creates `.venv`, activates it, upgrades `pip`, and installs `packages\contracts`, `packages\canonical-model`, and `services\collector\automation`):

```powershell
.\scripts\setup-collector-automation.ps1
```

(Dot-source `. .\scripts\setup-collector-automation.ps1` if you also want `.venv` left active in your current shell; `.\scripts\walk-linkedin-conversations.ps1` automatically uses `.venv\Scripts\python.exe` if present.)

> **Note:** On non-Windows hosts (`Linux`/`macOS`), `uiautomation` is automatically skipped by environment markers (`sys_platform == 'win32'`) while all pure-Python tests still run.

### 4. Prepare Chrome & Run a Dry-Run Inspection (No Clicking)

1. Open your normal Google Chrome window at **100% zoom**, keep it visible on screen (not minimized), and log into LinkedIn Messaging (`https://www.linkedin.com/messaging/`).
2. Manually click the conversation where you want to start (usually the top/newest conversation).
3. Run the dry-run inspector in Windows PowerShell:

```powershell
.\scripts\walk-linkedin-conversations.ps1 --dry-run
```

Verify the output prints the Chrome window title, the list of visible conversation rows with `*` beside the active row, their screen coordinates, and the next target row.

> **Troubleshooting if 0 rows appear on `--dry-run`:**
> - Ensure Chrome is visible (not minimized) and on `linkedin.com/messaging/`, and that DevTools is not covering/stealing focus.
> - Chrome enables its accessibility tree automatically when queried by UI Automation, though occasionally a freshly launched Chrome instance needs a second `--dry-run` call (or `--force-renderer-accessibility` on Chrome's launch shortcut if accessibility remains disabled by policy).

---

## Usage Examples

Walk and capture up to **10** conversations using default randomized `4.0–9.0 s` delays:

```powershell
.\scripts\walk-linkedin-conversations.ps1 --max-conversations 10
```

Incremental sync — stop automatically as soon as the walker hits a thread ID already recorded in `SyncCheckpoint`:

```powershell
.\scripts\walk-linkedin-conversations.ps1 --max-conversations 50 --stop-on-seen
```

Resume backfill after reloading Chrome — scroll the sidebar down from the top until locating the last checkpointed conversation, select the next uncaptured row below it, and keep walking older history:

```powershell
.\scripts\walk-linkedin-conversations.ps1 --resume --max-conversations 50
```

*(If your checkpoint predates UIA title tracking or you want to jump straight below a specific contact name/snippet, pass `--resume-target "Contact Name"`.)*

Reload LinkedIn Messaging, iterate across the inbox dropdown filters (`Focused`, `Other`, `Archived`, `Spam`), and capture only conversations that have not yet been captured:

```powershell
.\scripts\sync-linkedin-conversations.ps1 --max-conversations 100
```

Or sweep every filter all the way down without stopping early on consecutive seen rows (`--seen-streak-limit 0`) and skip any thread already recorded in the Capture Receiver (`--skip-known-threads`):

```powershell
.\scripts\sync-linkedin-conversations.ps1 --max-conversations 200 --seen-streak-limit 0 --skip-known-threads
```

Use custom filters or pacing:

```powershell
.\scripts\walk-linkedin-conversations.ps1 `
  --max-conversations 25 `
  --min-delay 5.0 `
  --max-delay 11.0 `
  --hotkey ctrl+shift+y `
  --receiver-url http://127.0.0.1:8787 `
  --api-key YOUR_API_KEY
```

All CLI flags (`kass-walk-linkedin --help`):

| Flag | Default | Description |
|---|---|---|
| `--receiver-url` | `$env:CAPTURE_RECEIVER_URL` or `http://127.0.0.1:8787` | Capture Receiver base URL |
| `--api-key` | `$env:CAPTURE_API_KEY` or empty | API key sent via `X-API-Key` |
| `--max-conversations` | `10` | Maximum conversations to capture in one run |
| `--min-delay` | `4.0` | Minimum randomized dwell seconds between clicks |
| `--max-delay` | `9.0` | Maximum randomized dwell seconds between clicks |
| `--hotkey` | `ctrl+shift+y` | Extension shortcut (`modifiers+key`, e.g. `ctrl+shift+u`) |
| `--checkpoint-file` | `~/.kass-collector/linkedin-messaging-checkpoints.json` | JSON `SyncCheckpoint` file path |
| `--stop-on-seen` | `false` | Stop when encountering an already-checkpointed `thread_id` |
| `--resume` | `false` | Scroll sidebar down to last checkpointed row and continue below it |
| `--resume-target` | empty | Optional name/snippet to scroll down to before continuing (implies `--resume`) |
| `--max-resume-scrolls` | `80` | Maximum sidebar scroll steps while searching during `--resume` |
| `--sync-uncaptured` | `false` | Reload Messaging, iterate across filters, and capture only uncaptured conversations |
| `--filters` | `Focused,Other,Archived,Spam` | Comma-separated inbox filters to walk in `--sync-uncaptured` mode |
| `--reload-hotkey` | `ctrl+r` | Chrome reload hotkey executed at start of `--sync-uncaptured` |
| `--seen-streak-limit` | `15` | Stop scanning a filter after `N` consecutive already-captured rows (`0` = scan to bottom) |
| `--skip-known-threads` | `false` | Also skip threads whose URL ID is already known in `GET /captures/known` or checkpoint |
| `--dry-run` | `false` | Inspect Chrome UIA tree and print visible rows, discovered filters, and target coordinates without input |

## Walking & Capturing LinkedIn Notifications

Use `.\scripts\walk-linkedin-notifications.ps1` (`kass-walk-notifications`) to drive Chrome via OS-level keyboard & mouse input only through `https://www.linkedin.com/notifications/`:

1. Focuses Chrome, navigates to `/notifications/` via `Ctrl+L` + Win32 Unicode typing + `Enter` (if not already there), optionally clicks a filter pill (`--filter Mentions`), and loads known captures (`GET /captures/known`) + local notification checkpoints (`~/.kass-collector/notifications-checkpoint.json`).
2. Triggers `Ctrl+Shift+Y` once per distinct `/notifications/` viewport to capture visible notification summaries and target URLs without re-capturing on `Alt+Left` return.
3. Inspects notification cards via read-only UIA, skips previously captured cards/destinations (unless `--no-skip-known`), selects the next unvisited item inside the safe notification body target box, and clicks it with humanized Bezier mouse movement.
4. On LinkedIn posts (`/feed/foryou/?highlightedUpdateUrn=...`, `/feed/update/`, `/posts/`, `/pulse/`), detects truncated `"…more"` / `"see more"` buttons, expands the full post content, triggers `Ctrl+Shift+Y` to capture the scoped post/comments/`@mentions` (keeping `@mentions` separate from `conversation_participants`), and waits for receiver confirmation.
5. Presses `Alt+Left` (falling back to Omnibox navigation if needed) to return to `/notifications/`, updates the local checkpoint, scrolls down when needed, and repeats (stopping early when `--seen-streak-limit N` is reached).

Dry-run on Windows first to verify notification card coordinates and visible filter pills:

```powershell
.\scripts\walk-linkedin-notifications.ps1 --dry-run
```

Then capture Mentions (or all notifications; add `--no-capture` for dry navigation without extension capture):

```powershell
.\scripts\walk-linkedin-notifications.ps1 --filter Mentions --max-notifications 10
```

## Inspecting Captured Conversations

Captured files are written to `<PROJECT_REPOSITORY_PATH>\Default\RawData\LinkedIn\<batch>\` (`0001.html` + `0001.capture.json`). Dry-run the ingestor normalizer against a capture batch using:

```powershell
.\scripts\inspect-capture.ps1 C:\path\to\captures\Default\RawData\LinkedIn\<batch>
```
