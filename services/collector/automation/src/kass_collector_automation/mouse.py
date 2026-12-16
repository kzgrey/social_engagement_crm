from __future__ import annotations

import ctypes
from dataclasses import dataclass
import math
import random
import sys
import time
from typing import Protocol


class FailsafeAbortError(RuntimeError):
    """Raised when the user moves the cursor into the top-left corner abort zone."""


@dataclass(frozen=True)
class ScreenRect:
    left: int
    top: int
    right: int
    bottom: int

    @property
    def width(self) -> int:
        return max(0, self.right - self.left)

    @property
    def height(self) -> int:
        return max(0, self.bottom - self.top)

    @property
    def center(self) -> tuple[int, int]:
        return (self.left + self.width // 2, self.top + self.height // 2)


@dataclass(frozen=True)
class MouseStep:
    x: int
    y: int
    delay_s: float


class InputBackend(Protocol):
    def get_cursor_pos(self) -> tuple[int, int]: ...

    def get_screen_bounds(self) -> ScreenRect: ...

    def move_mouse_human(self, target_x: int, target_y: int) -> None: ...

    def click_left(self, hold_min_s: float = 0.055, hold_max_s: float = 0.125) -> None: ...

    def scroll_wheel(self, ticks: int) -> None: ...

    def press_hotkey(self, hotkey: str) -> None: ...

    def type_text(self, text: str) -> None: ...


def pick_random_screen_point(
    bounds: ScreenRect,
    *,
    margin_px: int = 60,
    rng: random.Random | None = None,
) -> tuple[int, int]:
    """Pick a safe random point on the active display, staying clear of screen edges and (<=5, <=5) failsafe."""
    gen = rng or random.Random()
    if bounds.width <= 20 or bounds.height <= 20:
        x, y = bounds.center
    else:
        mx = min(margin_px, max(4, bounds.width // 6))
        my = min(margin_px, max(4, bounds.height // 6))
        x = gen.randint(bounds.left + mx, max(bounds.left + mx, bounds.right - mx))
        y = gen.randint(bounds.top + my, max(bounds.top + my, bounds.bottom - my))

    if x <= 10 and y <= 10:
        x = max(x, bounds.left + 40)
        y = max(y, bounds.top + 40)
    return (x, y)


def pick_safe_target_point(
    rect: ScreenRect,
    *,
    rng: random.Random | None = None,
) -> tuple[int, int]:
    """Pick a randomized point inside the safe center text region of a LinkedIn row.

    Avoids the left bulk-select checkbox/avatar (~0-28%) and the right options menu (~75-100%).
    """
    gen = rng or random.Random()
    if rect.width <= 12 or rect.height <= 8:
        return rect.center

    x_min = rect.left + int(rect.width * 0.30)
    x_max = rect.left + int(rect.width * 0.72)
    y_min = rect.top + int(rect.height * 0.28)
    y_max = rect.bottom - int(rect.height * 0.28)
    if x_max <= x_min:
        x_min, x_max = rect.left + 2, rect.right - 2
    if y_max <= y_min:
        y_min, y_max = rect.top + 2, rect.bottom - 2

    return (gen.randint(x_min, max(x_min, x_max)), gen.randint(y_min, max(y_min, y_max)))


def generate_human_path(
    start: tuple[int, int],
    end: tuple[int, int],
    *,
    steps: int | None = None,
    jitter_px: float = 2.0,
    duration_s: float | None = None,
    rng: random.Random | None = None,
) -> list[MouseStep]:
    """Generate a cubic-Bezier mouse trajectory with inconsistent human velocity and micro-jitter."""
    gen = rng or random.Random()
    sx, sy = start
    ex, ey = end
    dx = ex - sx
    dy = ey - sy
    distance = math.hypot(dx, dy)

    if distance < 2.0:
        return [MouseStep(x=ex, y=ey, delay_s=gen.uniform(0.01, 0.03))]

    if steps is None:
        steps = max(14, min(70, int(distance / 14.0) + gen.randint(4, 14)))
    if duration_s is None:
        speed_regime = gen.choice((0.65, 1.0, 1.45, 1.85))
        base_dur = 0.16 + (distance / 1700.0) * gen.uniform(0.8, 1.3)
        duration_s = min(1.50, max(0.16, base_dur * speed_regime * gen.uniform(0.85, 1.25)))

    # Perpendicular unit vector for natural arc curvature
    ux = -dy / distance
    uy = dx / distance
    arc_mag = min(85.0, distance * gen.uniform(0.06, 0.22)) * gen.choice((-1.0, 1.0))

    c1x = sx + dx * gen.uniform(0.20, 0.40) + ux * arc_mag * gen.uniform(0.55, 1.15)
    c1y = sy + dy * gen.uniform(0.20, 0.40) + uy * arc_mag * gen.uniform(0.55, 1.15)
    c2x = sx + dx * gen.uniform(0.60, 0.82) + ux * arc_mag * gen.uniform(0.25, 0.85)
    c2y = sy + dy * gen.uniform(0.60, 0.82) + uy * arc_mag * gen.uniform(0.25, 0.85)

    # Skewed/modulated progress warp creates variable acceleration & deceleration bursts
    warp_power = gen.uniform(0.65, 1.45)
    surge_freq = gen.uniform(1.0, 2.5)
    surge_phase = gen.uniform(0.0, math.tau)
    surge_amp = gen.uniform(0.015, 0.055)

    base_step_delay = duration_s / steps
    tempo_mult = gen.uniform(0.75, 1.35)
    prev_t = 0.0
    trajectory: list[MouseStep] = []

    for i in range(1, steps + 1):
        linear_t = i / steps
        if i < steps:
            warped_u = linear_t**warp_power
            mj = (warped_u**3) * (10.0 - 15.0 * warped_u + 6.0 * (warped_u**2))
            envelope = math.sin(math.pi * linear_t)
            modulated = mj + envelope * surge_amp * math.sin(surge_freq * math.pi * linear_t + surge_phase)
            t = max(prev_t, min(1.0, modulated))
        else:
            t = 1.0
        prev_t = t
        omt = 1.0 - t

        bx = (omt**3) * sx + 3 * (omt**2) * t * c1x + 3 * omt * (t**2) * c2x + (t**3) * ex
        by = (omt**3) * sy + 3 * (omt**2) * t * c1y + 3 * omt * (t**2) * c2y + (t**3) * ey

        if i < steps:
            # Taper jitter down near endpoints
            envelope = math.sin(math.pi * linear_t)
            jx = gen.gauss(0.0, jitter_px * envelope)
            jy = gen.gauss(0.0, jitter_px * envelope)
            px = int(round(bx + jx))
            py = int(round(by + jy))
        else:
            px, py = ex, ey

        # Correlated tempo drift + occasional mid-flight micro-hesitations for inconsistent velocity
        tempo_mult = max(0.42, min(2.15, tempo_mult * gen.uniform(0.80, 1.25)))
        hesitation = gen.uniform(1.8, 3.4) if (2 < i < steps - 2 and gen.random() < 0.09) else 1.0
        step_delay = max(0.004, base_step_delay * tempo_mult * hesitation * gen.uniform(0.75, 1.30))
        trajectory.append(MouseStep(x=px, y=py, delay_s=step_delay))

    return trajectory


_VK_MAP: dict[str, int] = {
    "ctrl": 0x11,
    "control": 0x11,
    "shift": 0x10,
    "alt": 0x12,
    "menu": 0x12,
    "win": 0x5B,
    "enter": 0x0D,
    "return": 0x0D,
    "tab": 0x09,
    "esc": 0x1B,
    "escape": 0x1B,
    "space": 0x20,
    "left": 0x25,
    "up": 0x26,
    "right": 0x27,
    "down": 0x28,
    "home": 0x24,
    "end": 0x23,
}


def parse_hotkey(hotkey: str) -> tuple[list[int], int]:
    parts = [p.strip().lower() for p in hotkey.split("+") if p.strip()]
    if not parts:
        raise ValueError("Hotkey cannot be empty")
    vks: list[int] = []
    for part in parts:
        if part in _VK_MAP:
            vks.append(_VK_MAP[part])
        elif len(part) == 1 and part.isalnum():
            vks.append(ord(part.upper()))
        elif part.startswith("f") and part[1:].isdigit():
            fn = int(part[1:])
            if 1 <= fn <= 24:
                vks.append(0x6F + fn)
            else:
                raise ValueError(f"Unsupported function key '{part}'")
        else:
            raise ValueError(f"Unsupported hotkey token '{part}' in '{hotkey}'")
    return vks[:-1], vks[-1]


class Win32InputBackend:
    """Native Windows SendInput backend (physical screen coordinates, DPI-aware)."""

    _INPUT_MOUSE = 0
    _INPUT_KEYBOARD = 1
    _MOUSEEVENTF_MOVE = 0x0001
    _MOUSEEVENTF_LEFTDOWN = 0x0002
    _MOUSEEVENTF_LEFTUP = 0x0004
    _MOUSEEVENTF_WHEEL = 0x0800
    _MOUSEEVENTF_VIRTUALDESK = 0x4000
    _MOUSEEVENTF_ABSOLUTE = 0x8000
    _KEYEVENTF_KEYUP = 0x0002
    _KEYEVENTF_UNICODE = 0x0004
    _WHEEL_DELTA = 120

    def __init__(self, *, failsafe: bool = True, rng: random.Random | None = None) -> None:
        if sys.platform != "win32":
            raise RuntimeError("Win32InputBackend is only supported on Windows.")
        self.failsafe = failsafe
        self.rng = rng or random.Random()
        self._user32 = ctypes.windll.user32  # type: ignore[attr-defined]
        self._init_dpi_awareness()
        self._init_ctypes()

    def _init_dpi_awareness(self) -> None:
        try:
            # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
            self._user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
        except Exception:
            try:
                self._user32.SetProcessDPIAware()
            except Exception:
                pass

    def _init_ctypes(self) -> None:
        from ctypes import wintypes

        class _POINT(ctypes.Structure):
            _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]

        class _MOUSEINPUT(ctypes.Structure):
            _fields_ = [
                ("dx", wintypes.LONG),
                ("dy", wintypes.LONG),
                ("mouseData", wintypes.DWORD),
                ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD),
                ("dwExtraInfo", ctypes.c_size_t),
            ]

        class _KEYBDINPUT(ctypes.Structure):
            _fields_ = [
                ("wVk", wintypes.WORD),
                ("wScan", wintypes.WORD),
                ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD),
                ("dwExtraInfo", ctypes.c_size_t),
            ]

        class _HARDWAREINPUT(ctypes.Structure):
            _fields_ = [
                ("uMsg", wintypes.DWORD),
                ("wParamL", wintypes.WORD),
                ("wParamH", wintypes.WORD),
            ]

        class _INPUT_UNION(ctypes.Union):
            _fields_ = [
                ("mi", _MOUSEINPUT),
                ("ki", _KEYBDINPUT),
                ("hi", _HARDWAREINPUT),
            ]

        class _INPUT(ctypes.Structure):
            _fields_ = [("type", wintypes.DWORD), ("u", _INPUT_UNION)]

        class _MONITORINFO(ctypes.Structure):
            _fields_ = [
                ("cbSize", wintypes.DWORD),
                ("rcMonitor", wintypes.RECT),
                ("rcWork", wintypes.RECT),
                ("dwFlags", wintypes.DWORD),
            ]

        self._POINT = _POINT
        self._RECT = wintypes.RECT
        self._MONITORINFO = _MONITORINFO
        self._MOUSEINPUT = _MOUSEINPUT
        self._KEYBDINPUT = _KEYBDINPUT
        self._INPUT_UNION = _INPUT_UNION
        self._INPUT = _INPUT
        try:
            self._user32.MonitorFromRect.restype = wintypes.HMONITOR
        except Exception:
            pass

    def get_cursor_pos(self) -> tuple[int, int]:
        pt = self._POINT()
        if not self._user32.GetCursorPos(ctypes.byref(pt)):
            raise OSError("GetCursorPos failed")
        return (int(pt.x), int(pt.y))

    def get_screen_bounds(self) -> ScreenRect:
        """Return usable work-area bounds for the monitor currently holding the cursor."""
        try:
            cx, cy = self.get_cursor_pos()
            probe = self._RECT(cx, cy, cx + 1, cy + 1)
            hmon = self._user32.MonitorFromRect(ctypes.byref(probe), 2)
            if hmon:
                mi = self._MONITORINFO()
                mi.cbSize = ctypes.sizeof(self._MONITORINFO)
                if self._user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
                    rc = mi.rcWork
                    return ScreenRect(
                        left=int(rc.left),
                        top=int(rc.top),
                        right=int(rc.right),
                        bottom=int(rc.bottom),
                    )
        except Exception:
            pass

        w = max(800, int(self._user32.GetSystemMetrics(0)))
        h = max(600, int(self._user32.GetSystemMetrics(1)))
        return ScreenRect(left=0, top=0, right=w, bottom=h)

    def _check_failsafe(self) -> None:
        if not self.failsafe:
            return
        x, y = self.get_cursor_pos()
        if x <= 5 and y <= 5:
            raise FailsafeAbortError(
                f"Failsafe triggered: cursor moved to top-left corner ({x}, {y})."
            )

    def _to_absolute_virtual(self, x: int, y: int) -> tuple[int, int]:
        vx = int(self._user32.GetSystemMetrics(76))
        vy = int(self._user32.GetSystemMetrics(77))
        vw = max(2, int(self._user32.GetSystemMetrics(78)))
        vh = max(2, int(self._user32.GetSystemMetrics(79)))
        nx = int(round(((x - vx) * 65535) / (vw - 1)))
        ny = int(round(((y - vy) * 65535) / (vh - 1)))
        return max(0, min(65535, nx)), max(0, min(65535, ny))

    def _send_mouse(self, flags: int, dx: int = 0, dy: int = 0, data: int = 0) -> None:
        inp = self._INPUT(
            type=self._INPUT_MOUSE,
            u=self._INPUT_UNION(
                mi=self._MOUSEINPUT(
                    dx=dx,
                    dy=dy,
                    mouseData=ctypes.c_uint32(data).value,
                    dwFlags=flags,
                    time=0,
                    dwExtraInfo=0,
                )
            ),
        )
        sent = self._user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(self._INPUT))
        if sent != 1:
            raise OSError("Win32 SendInput (mouse) failed")

    def _send_key(self, vk: int, key_up: bool = False) -> None:
        flags = self._KEYEVENTF_KEYUP if key_up else 0
        inp = self._INPUT(
            type=self._INPUT_KEYBOARD,
            u=self._INPUT_UNION(
                ki=self._KEYBDINPUT(
                    wVk=vk,
                    wScan=0,
                    dwFlags=flags,
                    time=0,
                    dwExtraInfo=0,
                )
            ),
        )
        sent = self._user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(self._INPUT))
        if sent != 1:
            raise OSError("Win32 SendInput (keyboard) failed")

    def move_mouse_human(self, target_x: int, target_y: int) -> None:
        self._check_failsafe()
        start = self.get_cursor_pos()
        steps = generate_human_path(start, (target_x, target_y), rng=self.rng)
        flags = self._MOUSEEVENTF_MOVE | self._MOUSEEVENTF_ABSOLUTE | self._MOUSEEVENTF_VIRTUALDESK
        for step in steps:
            self._check_failsafe()
            ax, ay = self._to_absolute_virtual(step.x, step.y)
            self._send_mouse(flags, dx=ax, dy=ay)
            time.sleep(step.delay_s)

    def click_left(self, hold_min_s: float = 0.055, hold_max_s: float = 0.125) -> None:
        self._check_failsafe()
        self._send_mouse(self._MOUSEEVENTF_LEFTDOWN)
        time.sleep(self.rng.uniform(hold_min_s, hold_max_s))
        self._send_mouse(self._MOUSEEVENTF_LEFTUP)

    def scroll_wheel(self, ticks: int) -> None:
        if ticks == 0:
            return
        direction = 1 if ticks > 0 else -1
        for _ in range(abs(ticks)):
            self._check_failsafe()
            self._send_mouse(self._MOUSEEVENTF_WHEEL, data=direction * self._WHEEL_DELTA)
            time.sleep(self.rng.uniform(0.04, 0.11))

    def _send_unicode_unit(self, code_unit: int, key_up: bool = False) -> None:
        flags = self._KEYEVENTF_UNICODE | (self._KEYEVENTF_KEYUP if key_up else 0)
        inp = self._INPUT(
            type=self._INPUT_KEYBOARD,
            u=self._INPUT_UNION(
                ki=self._KEYBDINPUT(
                    wVk=0,
                    wScan=code_unit & 0xFFFF,
                    dwFlags=flags,
                    time=0,
                    dwExtraInfo=0,
                )
            ),
        )
        sent = self._user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(self._INPUT))
        if sent != 1:
            raise OSError("Win32 SendInput (unicode keyboard) failed")

    def press_hotkey(self, hotkey: str) -> None:
        self._check_failsafe()
        modifiers, main_vk = parse_hotkey(hotkey)
        for mod in modifiers:
            self._send_key(mod, key_up=False)
            time.sleep(self.rng.uniform(0.015, 0.035))
        self._send_key(main_vk, key_up=False)
        time.sleep(self.rng.uniform(0.04, 0.08))
        self._send_key(main_vk, key_up=True)
        for mod in reversed(modifiers):
            time.sleep(self.rng.uniform(0.015, 0.035))
            self._send_key(mod, key_up=True)

    def type_text(self, text: str) -> None:
        """Type text character-by-character using native Win32 KEYEVENTF_UNICODE events."""
        self._check_failsafe()
        raw = text.encode("utf-16-le")
        for idx in range(0, len(raw), 2):
            self._check_failsafe()
            unit = int.from_bytes(raw[idx : idx + 2], "little")
            self._send_unicode_unit(unit, key_up=False)
            time.sleep(self.rng.uniform(0.010, 0.028))
            self._send_unicode_unit(unit, key_up=True)
            time.sleep(self.rng.uniform(0.014, 0.045))
