"""ESP32-S3 BLE HID HTTP client & per-device registry.

Provides an out-of-band hardware input channel (mouse/pointer, keyboard,
consumer keys, lock-screen wake/passcode) for iOS devices paired with an
ESP32-S3 SuperMini running ``firmware/esp32s3_hid``.

Security note: device URLs and UDIDs come strictly from runtime config /
gitignored ``.env``. Never log request payloads (they may carry passcodes).
"""

from __future__ import annotations

import json
import random
import subprocess
import sys
import threading
import time
from typing import Dict, List, Optional

import requests
from requests.adapters import HTTPAdapter

from utils.app_errors import AppError, ErrorCode
from utils.logging_setup import get_logger

_log = get_logger(__name__)

VALID_HID_MODES = ("auto", "hid", "wda")
VALID_HID_ORIENTATIONS = (
    "auto",
    "portrait",
    "landscape_right",
    "landscape_left",
    "portrait_upside_down",
)
_HEALTH_TTL_SEC = 5.0


def transform_hid_xy(nx: float, ny: float, orientation: str) -> tuple[float, float]:
    """Map logical screen ratios (0..1) onto iOS's physical portrait digitizer panel."""
    x = _clamp01(nx)
    y = _clamp01(ny)
    orient = (orientation or "portrait").strip().lower()
    if orient == "landscape_right":
        return _clamp01(1.0 - y), x
    if orient == "landscape_left":
        return y, _clamp01(1.0 - x)
    if orient == "portrait_upside_down":
        return _clamp01(1.0 - x), _clamp01(1.0 - y)
    return x, y


def normalize_base_url(url: str) -> str:
    raw = (url or "").strip().rstrip("/")
    if not raw:
        return ""
    if "://" not in raw:
        raw = f"http://{raw}"
    return raw


def parse_hid_map(raw: str) -> Dict[str, str]:
    """Parse ``IOS_ESP32_HID_MAP`` as JSON object or comma-separated ``udid=url`` pairs."""
    text = (raw or "").strip()
    if not text:
        return {}
    result: Dict[str, str] = {}
    if text.startswith("{"):
        try:
            data = json.loads(text)
        except ValueError as exc:
            _log.warning("Invalid IOS_ESP32_HID_MAP JSON: %s", exc)
            return {}
        if isinstance(data, dict):
            for k, v in data.items():
                udid = str(k or "").strip()
                base = normalize_base_url(str(v or ""))
                if udid and base:
                    result[udid] = base
        return result
    for entry in text.split(","):
        item = entry.strip()
        if not item or "=" not in item:
            continue
        udid, url = item.split("=", 1)
        udid = udid.strip()
        base = normalize_base_url(url)
        if udid and base:
            result[udid] = base
    return result


def is_pure_ascii_hid(text: str) -> bool:
    """Return True when every character maps to the firmware's US ASCII HID table."""
    for ch in text:
        code = ord(ch)
        if 0x20 <= code <= 0x7E or ch in ("\r", "\n", "\t", "\b"):
            continue
        return False
    return True


def _is_cjk(ch: str) -> bool:
    code = ord(ch)
    return (
        0x4E00 <= code <= 0x9FFF
        or 0x3400 <= code <= 0x4DBF
        or 0x20000 <= code <= 0x2A6DF
        or 0xF900 <= code <= 0xFAFF
    )


def text_to_pinyin_keystrokes(text: str) -> Optional[str]:
    """Convert mixed Chinese/ASCII text into Pinyin keystrokes for iOS IME.

    Consecutive CJK characters are joined as lowercase pinyin followed by a
    single trailing space so iOS Pinyin commits the phrase. ASCII characters,
    digits, and ASCII punctuation are preserved as-is. Returns ``None`` if
    ``pypinyin`` is unavailable or any non-ASCII non-CJK symbol cannot be mapped.
    """
    if not text:
        return ""
    if is_pure_ascii_hid(text):
        return text
    try:
        from pypinyin import Style, lazy_pinyin  # type: ignore
    except ImportError:
        return None

    out: List[str] = []
    cjk_buf: List[str] = []

    def _flush_cjk() -> None:
        if not cjk_buf:
            return
        syllables = lazy_pinyin("".join(cjk_buf), style=Style.NORMAL, errors="ignore")
        joined = "".join(s.lower() for s in syllables if s and s.isascii())
        if joined:
            out.append(joined)
            out.append(" ")
        cjk_buf.clear()

    for ch in text:
        if _is_cjk(ch):
            cjk_buf.append(ch)
        elif is_pure_ascii_hid(ch):
            _flush_cjk()
            out.append(ch)
        else:
            # Map common CJK punctuation; otherwise let caller fall back to paste.
            punct_map = {
                "，": ",", "。": ".", "！": "!", "？": "?",
                "：": ":", "；": ";", "（": "(", "）": ")",
                "“": '"', "”": '"', "‘": "'", "’": "'", "、": ",",
            }
            mapped = punct_map.get(ch)
            if mapped is None:
                return None
            _flush_cjk()
            out.append(mapped)

    _flush_cjk()
    result = "".join(out)
    return result if result else None


def set_host_clipboard(text: str) -> bool:
    """Copy text to the macOS clipboard (for Universal Clipboard paste fallback)."""
    if sys.platform != "darwin":
        return False
    try:
        res = subprocess.run(
            ["pbcopy"],
            input=str(text).encode("utf-8"),
            timeout=3,
            check=False,
        )
        return res.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _clamp01(value: float) -> float:
    return max(0.0, min(1.0, float(value)))


class ESP32HidClient:
    """Thin HTTP client for one ESP32-S3 BLE HID board."""

    def __init__(self, base_url: str, timeout: float = 3.0, *, humanize: bool = False) -> None:
        self.base_url = normalize_base_url(base_url)
        self.timeout = max(0.5, float(timeout or 3.0))
        self.humanize = bool(humanize)
        self._session = requests.Session()
        # Never route LAN ESP32 requests through HTTP_PROXY / ALL_PROXY.
        self._session.trust_env = False
        adapter = HTTPAdapter(pool_connections=4, pool_maxsize=32)
        self._session.mount("http://", adapter)
        self._session.mount("https://", adapter)
        self._touch_lock = threading.Lock()

    def _jitter_xy(self, nx: float, ny: float, radius: float = 0.0025) -> tuple[float, float]:
        x = _clamp01(nx)
        y = _clamp01(ny)
        if not self.humanize:
            return x, y
        return (
            _clamp01(x + random.uniform(-radius, radius)),
            _clamp01(y + random.uniform(-radius, radius)),
        )

    def _request(
        self,
        method: str,
        path: str,
        payload: Optional[dict] = None,
        *,
        timeout: Optional[float] = None,
    ) -> dict:
        url = f"{self.base_url}{path}"
        req_timeout = self.timeout if timeout is None else float(timeout)
        try:
            resp = self._session.request(
                method,
                url,
                json=payload if payload is not None else None,
                timeout=req_timeout,
            )
        except requests.RequestException as exc:
            raise AppError(
                ErrorCode.INTERNAL_ERROR,
                f"ESP32-HID unreachable ({path}): {exc.__class__.__name__}",
                {"path": path},
            ) from exc

        try:
            data = resp.json() if resp.content else {}
        except ValueError:
            data = {}

        if resp.status_code >= 400:
            err_code = data.get("error") if isinstance(data, dict) else ""
            if resp.status_code == 503 and err_code == "ble_not_connected":
                raise AppError(
                    ErrorCode.INTERNAL_ERROR,
                    "ESP32-HID Bluetooth is not connected to the device",
                    {"path": path, "status": 503, "error": err_code},
                )
            raise AppError(
                ErrorCode.INTERNAL_ERROR,
                f"ESP32-HID error HTTP {resp.status_code} ({err_code or path})",
                {"path": path, "status": resp.status_code, "error": err_code},
            )
        return data if isinstance(data, dict) else {"ok": True}

    def health(self, timeout: float = 1.5) -> dict:
        return self._request("GET", "/health", timeout=timeout)

    def tap(self, nx: float, ny: float, hold_ms: int = 60) -> dict:
        jx, jy = self._jitter_xy(nx, ny, radius=0.0025)
        hold = int(hold_ms)
        if self.humanize:
            hold = max(35, min(120, hold + random.randint(-15, 15)))
        return self._request(
            "POST",
            "/tap",
            {
                "nx": jx,
                "ny": jy,
                "hold_ms": max(10, min(5000, hold)),
            },
        )

    def double_tap(self, nx: float, ny: float) -> dict:
        jx, jy = self._jitter_xy(nx, ny, radius=0.0025)
        return self._request(
            "POST",
            "/doubletap",
            {"nx": jx, "ny": jy},
        )

    def long_press(self, nx: float, ny: float, duration_ms: int = 800) -> dict:
        jx, jy = self._jitter_xy(nx, ny, radius=0.0025)
        return self._request(
            "POST",
            "/longpress",
            {
                "nx": jx,
                "ny": jy,
                "duration_ms": max(50, min(5000, int(duration_ms))),
            },
        )

    def swipe(
        self,
        nx1: float,
        ny1: float,
        nx2: float,
        ny2: float,
        duration_ms: int = 300,
        hold_end_ms: int = 0,
    ) -> dict:
        jx1, jy1 = self._jitter_xy(nx1, ny1, radius=0.003)
        jx2, jy2 = self._jitter_xy(nx2, ny2, radius=0.003)
        dur = int(duration_ms)
        if self.humanize:
            dur = int(round(dur * random.uniform(0.9, 1.1)))
        payload = {
            "nx1": jx1,
            "ny1": jy1,
            "nx2": jx2,
            "ny2": jy2,
            "duration_ms": max(40, min(5000, dur)),
        }
        if hold_end_ms and hold_end_ms > 0:
            payload["hold_end_ms"] = max(0, min(3000, int(hold_end_ms)))
        return self._request("POST", "/swipe", payload)

    def touch(self, nx: float, ny: float, action: int) -> dict:
        act = int(action)
        if act == 2:
            if not self._touch_lock.acquire(blocking=False):
                return {"ok": True, "dropped": True}
        else:
            self._touch_lock.acquire()
        try:
            return self._request(
                "POST",
                "/touch",
                {
                    "nx": _clamp01(nx),
                    "ny": _clamp01(ny),
                    "action": act,
                },
            )
        finally:
            self._touch_lock.release()

    def move(self, nx: float, ny: float, buttons: int = 0) -> dict:
        return self._request(
            "POST",
            "/move",
            {
                "nx": _clamp01(nx),
                "ny": _clamp01(ny),
                "buttons": int(buttons),
            },
        )

    def rel_move(self, dx: int, dy: int, wheel: int = 0, buttons: int = 0) -> dict:
        return self._request(
            "POST",
            "/rel_move",
            {
                "dx": max(-127, min(127, int(dx))),
                "dy": max(-127, min(127, int(dy))),
                "wheel": max(-127, min(127, int(wheel))),
                "buttons": int(buttons),
            },
        )

    def scroll(self, v_delta: float, h_delta: float = 0.0) -> dict:
        wheel = 0
        if v_delta:
            scaled = int(round(-float(v_delta) / 60.0))
            if scaled == 0:
                scaled = -3 if v_delta > 0 else 3
            wheel = max(-20, min(20, scaled))
        dx = 0
        if h_delta:
            dx = max(-40, min(40, int(round(float(h_delta) / 10.0))))
        return self.rel_move(dx=dx, dy=0, wheel=wheel, buttons=0)

    def input_text(self, text: str, delay_ms: int = 30) -> dict:
        text = str(text)
        delay = int(delay_ms)
        if self.humanize:
            delay = max(15, min(180, delay + random.randint(-8, 8)))
        res = self._request(
            "POST",
            "/type",
            {
                "text": text,
                "delay_ms": max(8, min(300, delay)),
            },
            timeout=max(self.timeout, 1.5 + len(text) * (delay + 30) / 1000.0),
        )
        if not isinstance(res, dict):
            res = {"raw": res}
        # Firmware skips unmappable chars silently; never let that surface as success.
        expected = sum(
            1
            for ch in text
            if 0x20 <= ord(ch) <= 0x7E or ch in ("\r", "\n", "\t", "\b")
        )
        sent = int(res.get("sent") or 0)
        res["sent"] = sent
        res["expected"] = expected
        res["partial"] = bool(sent < expected)
        if expected > 0 and res["partial"]:
            res["ok"] = False
        return res

    def key(self, name: str) -> dict:
        return self._request("POST", "/key", {"key": str(name)})

    def combo(self, modifiers: List[str], key: str, hold_ms: int = 40) -> dict:
        return self._request(
            "POST",
            "/combo",
            {
                "modifiers": [str(m) for m in (modifiers or [])],
                "key": str(key),
                "hold_ms": max(10, min(2000, int(hold_ms))),
            },
        )

    def wake_and_unlock(self, passcode: str = "") -> dict:
        """Wake screen (menu 0x0040), prime lock screen (space), optionally type passcode."""
        self.key("menu")
        time.sleep(0.9)
        self.key("space")
        code = str(passcode or "")
        if code:
            time.sleep(0.7)
            self.input_text(code, delay_ms=80)
        return {"ok": True, "woken": True, "typed_passcode": bool(code)}

    def release_all(self) -> dict:
        return self._request("POST", "/release-all", {})

    def ble_reconnect(self, delay_ms: int = 1200) -> dict:
        return self._request(
            "POST",
            "/ble/reconnect",
            {"delay_ms": max(400, min(5000, int(delay_ms)))},
        )

    def reboot(self) -> dict:
        return self._request("POST", "/reboot", {})


class ESP32HidRegistry:
    """Thread-safe registry mapping iOS UDIDs to ESP32-S3 HID clients & modes."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._clients: Dict[str, ESP32HidClient] = {}
        self._modes: Dict[str, str] = {}
        self._orientations: Dict[str, str] = {}
        self._default_mode: str = "auto"
        self._timeout: float = 3.0
        self._health_cache: Dict[str, tuple[float, dict]] = {}
        self._health_locks: Dict[str, threading.Lock] = {}

    def _health_lock(self, udid: str) -> threading.Lock:
        with self._lock:
            lock = self._health_locks.get(udid)
            if lock is None:
                lock = threading.Lock()
                self._health_locks[udid] = lock
            return lock

    def configure(self, config: dict) -> None:
        raw_map = str(config.get("IOS_ESP32_HID_MAP", "") or "")
        default_mode = str(config.get("IOS_ESP32_HID_DEFAULT_MODE", "auto") or "auto").strip().lower()
        if default_mode not in VALID_HID_MODES:
            default_mode = "auto"
        try:
            timeout = max(0.5, float(config.get("IOS_ESP32_HID_TIMEOUT", 3.0) or 3.0))
        except (TypeError, ValueError):
            timeout = 3.0

        mapping = parse_hid_map(raw_map)
        humanize = str(config.get("IOS_ESP32_HID_HUMANIZE", "0")) == "1"
        with self._lock:
            self._default_mode = default_mode
            self._timeout = timeout
            self._clients = {
                udid: ESP32HidClient(url, timeout=timeout, humanize=humanize)
                for udid, url in mapping.items()
            }
            self._modes = {udid: default_mode for udid in mapping}
            self._orientations = {udid: "auto" for udid in mapping}
            self._health_cache.clear()
        if mapping:
            _log.info(
                "ESP32-HID configured for %d iOS device(s) (default mode=%s, humanize=%s)",
                len(mapping),
                default_mode,
                humanize,
            )

    def is_configured(self, udid: str) -> bool:
        with self._lock:
            return udid in self._clients

    def get_client(self, udid: str) -> Optional[ESP32HidClient]:
        with self._lock:
            return self._clients.get(udid)

    def get_mode(self, udid: str) -> str:
        with self._lock:
            return self._modes.get(udid, self._default_mode)

    def get_orientation(self, udid: str) -> str:
        with self._lock:
            return self._orientations.get(udid, "auto")

    def set_orientation(self, udid: str, orientation: str) -> dict:
        norm = (orientation or "").strip().lower()
        if norm not in VALID_HID_ORIENTATIONS:
            raise AppError(
                ErrorCode.BAD_REQUEST,
                f"Invalid HID orientation '{orientation}' (expected {'/'.join(VALID_HID_ORIENTATIONS)})",
            )
        with self._lock:
            if udid not in self._clients:
                raise AppError(
                    ErrorCode.BAD_REQUEST,
                    f"Device {udid} has no ESP32-HID board configured",
                )
            self._orientations[udid] = norm
        return self.status(udid, refresh=False)

    def set_mode(self, udid: str, mode: str) -> dict:
        norm = (mode or "").strip().lower()
        if norm not in VALID_HID_MODES:
            raise AppError(
                ErrorCode.BAD_REQUEST,
                f"Invalid HID mode '{mode}' (expected auto/hid/wda)",
            )
        with self._lock:
            if udid not in self._clients:
                raise AppError(
                    ErrorCode.BAD_REQUEST,
                    f"Device {udid} has no ESP32-HID board configured",
                )
            self._modes[udid] = norm
            self._health_cache.pop(udid, None)
        return self.status(udid, refresh=True)

    def invalidate(self, udid: str) -> None:
        with self._lock:
            self._health_cache.pop(udid, None)

    def status(self, udid: str, *, refresh: bool = False) -> dict:
        with self._lock:
            client = self._clients.get(udid)
            mode = self._modes.get(udid, self._default_mode)
            orient = self._orientations.get(udid, "auto")
            cached = self._health_cache.get(udid)
        if client is None:
            return {
                "configured": False,
                "mode": "wda",
                "orientation": "auto",
                "active_channel": "wda",
                "online": False,
                "ble_connected": False,
                "ble_encrypted": False,
                "ble_bonded": False,
                "ble_name": "",
                "fw_version": "",
                "rssi": None,
                "sub_touch": None,
                "sub_kbd": None,
                "sub_consumer": None,
                "touch_active": None,
                "tx_count": None,
                "last_notify_status": None,
                "ble_reconnects": None,
                "error": "",
            }

        now = time.monotonic()
        if not refresh and cached is not None and (now - cached[0]) < _HEALTH_TTL_SEC:
            raw = dict(cached[1])
        else:
            hlock = self._health_lock(udid)
            with hlock:
                with self._lock:
                    cached = self._health_cache.get(udid)
                now = time.monotonic()
                if not refresh and cached is not None and (now - cached[0]) < _HEALTH_TTL_SEC:
                    raw = dict(cached[1])
                else:
                    raw = {
                        "online": False,
                        "ble_connected": False,
                        "ble_encrypted": False,
                        "ble_bonded": False,
                        "ble_name": "",
                        "fw_version": "",
                        "rssi": None,
                        "sub_touch": None,
                        "sub_kbd": None,
                        "sub_consumer": None,
                        "touch_active": None,
                        "tx_count": None,
                        "last_notify_status": None,
                        "ble_reconnects": None,
                        "error": "",
                    }
                    try:
                        data = client.health(timeout=1.5)
                        raw.update(
                            {
                                "online": bool(data.get("ok", True)),
                                "ble_connected": bool(data.get("ble_connected", False)),
                                "ble_encrypted": bool(data.get("ble_encrypted", False)),
                                "ble_bonded": bool(data.get("ble_bonded", False)),
                                "ble_name": str(data.get("ble_name") or ""),
                                "fw_version": str(data.get("fw_version") or ""),
                                "rssi": data.get("rssi"),
                                "sub_touch": data.get("sub_touch"),
                                "sub_kbd": data.get("sub_kbd"),
                                "sub_consumer": data.get("sub_consumer"),
                                "touch_active": data.get("touch_active"),
                                "tx_count": data.get("tx_count"),
                                "last_notify_status": data.get("last_notify_status"),
                                "ble_reconnects": data.get("ble_reconnects"),
                                "error": "",
                            }
                        )
                    except AppError as exc:
                        raw["error"] = exc.message
                    with self._lock:
                        self._health_cache[udid] = (time.monotonic(), dict(raw))

        active_channel = "wda"
        if mode == "hid" or (mode == "auto" and raw["online"] and raw["ble_connected"]):
            active_channel = "hid"

        return {
            "configured": True,
            "mode": mode,
            "orientation": orient,
            "active_channel": active_channel,
            **raw,
        }

    def should_use_hid(self, udid: str) -> bool:
        with self._lock:
            if udid not in self._clients:
                return False
            mode = self._modes.get(udid, self._default_mode)
        if mode == "wda":
            return False
        if mode == "hid":
            return True
        st = self.status(udid, refresh=False)
        return bool(st["online"] and st["ble_connected"])


esp32_hid_registry = ESP32HidRegistry()
