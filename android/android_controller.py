"""Android controller implementing the same surface as WDAController."""

from __future__ import annotations

import threading
import time
from typing import Any, Optional, Tuple

from android.adb_client import AdbClient
from services.runtime_state import state
from utils.app_errors import AppError, ErrorCode
from utils.logging_setup import get_logger

_log = get_logger(__name__)

# Android KeyEvent mapping matching public/UI button names.
_BUTTON_KEYCODES = {
    "home": 3,
    "back": 4,
    "recent": 187,
    "appswitch": 187,
    "menu": 82,
    "power": 26,
    "lock": 223,
    "sleep": 223,
    "wake": 224,
    "unlock": 224,
    "volumeup": 24,
    "volumedown": 25,
    "snapshot": 120,
}


class AndroidController:
    def __init__(self, udid: str, adb: AdbClient) -> None:
        self.udid = udid
        self.adb = adb
        self._scrcpy: Any = None
        self._lock = threading.Lock()

    def attach_scrcpy(self, scrcpy_client: Any) -> None:
        with self._lock:
            self._scrcpy = scrcpy_client

    def detach_scrcpy(self) -> None:
        with self._lock:
            self._scrcpy = None

    def _live_scrcpy_control(self):
        with self._lock:
            sc = self._scrcpy
        if sc is not None and getattr(sc, "alive", False) and getattr(sc, "control", None) is not None:
            return sc.control
        return None

    def _to_scrcpy_xy(
        self,
        x: int,
        y: int,
        ref_w: Optional[int] = None,
        ref_h: Optional[int] = None,
    ) -> Tuple[int, int]:
        """Map physical/device coordinates into Scrcpy's scaled video resolution."""
        with self._lock:
            sc = self._scrcpy
        sw, sh = (getattr(sc, "resolution", None) or (0, 0)) if sc is not None else (0, 0)
        if not (sw and sh):
            return int(x), int(y)
        if ref_w and ref_h:
            rw, rh = int(ref_w), int(ref_h)
        else:
            dev = state.get_device(self.udid)
            rw = int(dev.screen_width or 0) if dev else 0
            rh = int(dev.screen_height or 0) if dev else 0
        if rw and rh and (rw, rh) != (sw, sh):
            sx = max(0, min(sw - 1, int(round(float(x) * sw / rw))))
            sy = max(0, min(sh - 1, int(round(float(y) * sh / rh))))
            return sx, sy
        return max(0, min(sw - 1, int(x))), max(0, min(sh - 1, int(y)))

    def tap(self, x: int, y: int) -> None:
        ctrl = self._live_scrcpy_control()
        if ctrl is not None:
            try:
                sx, sy = self._to_scrcpy_xy(x, y)
                ctrl.touch(sx, sy, 0)
                time.sleep(0.02)
                ctrl.touch(sx, sy, 1)
                return
            except Exception as exc:  # noqa: BLE001 — fallback to adb
                _log.debug("scrcpy tap failed on %s, falling back to adb: %s", self.udid, exc)
        self.adb.tap(self.udid, x, y)

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration: float = 0.3) -> None:
        ctrl = self._live_scrcpy_control()
        if ctrl is not None:
            try:
                sx1, sy1 = self._to_scrcpy_xy(x1, y1)
                sx2, sy2 = self._to_scrcpy_xy(x2, y2)
                ctrl.swipe(sx1, sy1, sx2, sy2, duration_ms=max(50, int(duration * 1000)))
                return
            except Exception as exc:  # noqa: BLE001
                _log.debug("scrcpy swipe failed on %s, falling back to adb: %s", self.udid, exc)
        self.adb.swipe(self.udid, x1, y1, x2, y2, duration)

    def touch(self, x: int, y: int, action: int) -> None:
        """Inject a raw touch event (0=DOWN, 1=UP, 2=MOVE) scaled to Scrcpy video size."""
        act = int(action)
        ctrl = self._live_scrcpy_control()
        if ctrl is not None:
            sx, sy = self._to_scrcpy_xy(x, y)
            ctrl.touch(sx, sy, act)
            return
        if act == 1:
            self.adb.tap(self.udid, int(x), int(y))

    def scroll(self, x: int, y: int, h_delta: float, v_delta: float) -> None:
        """Inject a scroll event at (x, y) scaled to Scrcpy video size."""
        ctrl = self._live_scrcpy_control()
        if ctrl is not None:
            sx, sy = self._to_scrcpy_xy(x, y)
            ctrl.scroll(sx, sy, float(h_delta), float(v_delta))

    def double_tap(self, x: int, y: int) -> None:
        self.tap(x, y)
        time.sleep(0.08)
        self.tap(x, y)

    def long_press(self, x: int, y: int, duration: float = 0.8) -> None:
        self.swipe(x, y, x, y, duration=max(0.4, duration))

    def input_text(self, text: str) -> None:
        self.adb.input_text(self.udid, text)

    def home(self) -> None:
        self.press_button("home")

    def lock(self) -> None:
        self.press_button("lock")

    def unlock(self) -> None:
        self.press_button("wake")
        self.adb.keyevent(self.udid, 82)

    def press_button(self, name: str) -> None:
        key = (name or "").strip().lower()
        if key == "rotate":
            ctrl = self._live_scrcpy_control()
            if ctrl is not None and hasattr(ctrl, "rotate_device"):
                ctrl.rotate_device()
                return
            raise AppError(ErrorCode.BAD_REQUEST, "rotate requires active scrcpy control")
        code = _BUTTON_KEYCODES.get(key)
        if code is None:
            raise AppError(ErrorCode.BAD_REQUEST, f"unknown Android button '{name}'")
        ctrl = self._live_scrcpy_control()
        if ctrl is not None:
            try:
                ctrl.keycode(code, 0)
                ctrl.keycode(code, 1)
                return
            except Exception:  # noqa: BLE001
                pass
        self.adb.keyevent(self.udid, code)

    def keyevent(self, code: int) -> None:
        self.adb.keyevent(self.udid, code)

    def set_pasteboard(self, text: str) -> None:
        self.adb.set_clipboard(self.udid, text)

    def get_pasteboard(self) -> str:
        return self.adb.get_clipboard(self.udid)

    def screenshot(self) -> bytes:
        return self.adb.screenshot_png(self.udid)

    def launch_app(self, bundle_id: str) -> None:
        self.adb.launch_app(self.udid, bundle_id)

    def terminate_app(self, bundle_id: str) -> None:
        self.adb.terminate_app(self.udid, bundle_id)

    def open_url(self, url: str) -> None:
        self.adb.open_url(self.udid, url)

    def get_window_size(self) -> Tuple[int, int]:
        return self.adb.get_screen_size(self.udid)

    def get_orientation(self) -> str:
        return self.adb.get_orientation(self.udid)

    def alert_text(self) -> Optional[str]:
        return None

    def alert_buttons(self) -> list[str]:
        return []

    def alert_accept(self) -> None:
        pass

    def alert_dismiss(self) -> None:
        pass

    def close(self) -> None:
        self.detach_scrcpy()
