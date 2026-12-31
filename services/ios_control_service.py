"""Control business logic: maps browser-space coords to device tap/swipe."""

from __future__ import annotations

import math
import threading
import time
from typing import Any, Dict, Optional, Tuple

from ios.esp32_hid import (
    esp32_hid_registry,
    is_pure_ascii_hid,
    set_host_clipboard,
    text_to_pinyin_keystrokes,
    transform_hid_xy,
)
from services import get_adapter
from services.runtime_state import state
from services.request_validators import as_number, map_display_to_device, require
from services.sync_service import sync_service
from utils.app_errors import AppError, ErrorCode
from utils.image_utils import to_data_url
from utils.logging_setup import get_logger

_log = get_logger(__name__)


class IOSControlService:
    _touch_starts: Dict[str, Tuple[float, float, float]] = {}
    _last_geom_refresh: Dict[str, float] = {}
    _foreground_lock = threading.Lock()
    _foreground_apps: Dict[str, str] = {}

    @classmethod
    def _device_size(cls, udid: str, controller, *, refresh: bool = False) -> Tuple[int, int]:
        dev = state.get_device(udid)
        if (
            not refresh
            and dev
            and dev.screen_width
            and dev.screen_height
            and dev.screen_width != dev.screen_height
        ):
            return int(dev.screen_width), int(dev.screen_height)
        w, h = controller.get_window_size()
        w, h = int(w or 0), int(h or 0)
        if dev and w and h:
            changed = dev.screen_width != w or dev.screen_height != h
            dev.screen_width, dev.screen_height = w, h
            if changed:
                try:
                    from services.event_bus import emit

                    emit("devices:changed", {"reason": "resized", "udid": udid})
                except Exception:
                    pass
        if not w or not h:
            raise AppError(
                ErrorCode.COORDINATE_MAPPING_FAILED,
                "Unknown device screen size; cannot map coordinates",
            )
        return w, h

    def _resolve_point(self, udid: str, controller, body: dict, xk: str, yk: str) -> Tuple[int, int]:
        """Resolve normalized (nx/ny), display_width/height, or raw pixel coords."""
        nkx = "n" + xk
        nky = "n" + yk
        if body.get(nkx) is not None and body.get(nky) is not None:
            nx = max(0.0, min(1.0, as_number(body[nkx], nkx)))
            ny = max(0.0, min(1.0, as_number(body[nky], nky)))
            dev_w, dev_h = self._device_size(udid, controller)
            tx = max(0, min(dev_w - 1, int(round(nx * dev_w))))
            ty = max(0, min(dev_h - 1, int(round(ny * dev_h))))
            return tx, ty

        x = as_number(body[xk], xk)
        y = as_number(body[yk], yk)
        dw, dh = body.get("display_width"), body.get("display_height")
        if dw and dh:
            dw_f = as_number(dw, "display_width")
            dh_f = as_number(dh, "display_height")
            ref_w, ref_h = dw_f, dh_f
            has_video = False
            vw, vh = body.get("video_width"), body.get("video_height")
            if vw and vh:
                vw_f = as_number(vw, "video_width")
                vh_f = as_number(vh, "video_height")
                if vw_f > 0 and vh_f > 0:
                    ref_w, ref_h = vw_f, vh_f
                    has_video = True
            dev_w, dev_h = self._device_size(udid, controller)
            if ref_w != ref_h and (ref_w > ref_h) != (dev_w > dev_h):
                now = time.monotonic()
                last = self._last_geom_refresh.get(udid, 0.0)
                if has_video or (now - last >= 2.0):
                    self._last_geom_refresh[udid] = now
                    try:
                        dev_w, dev_h = self._device_size(udid, controller, refresh=True)
                    except AppError:
                        pass
            dev = state.get_device(udid)
            orient = (dev.orientation if dev else "PORTRAIT") or "PORTRAIT"
            return map_display_to_device(
                x, y, dw_f, dh_f,
                dev_w, dev_h, orient,
            )
        return int(round(x)), int(round(y))

    def _normalized_xy(self, udid: str, controller, x: int, y: int) -> Tuple[float, float]:
        """Best-effort pixel → 0..1 normalization for cross-OS sync fanout."""
        try:
            w, h = self._device_size(udid, controller)
            return max(0.0, min(1.0, x / float(w))), max(0.0, min(1.0, y / float(h)))
        except Exception:
            return 0.5, 0.5

    @staticmethod
    def _try_hid(udid: str, fn) -> Tuple[bool, object]:
        """Try executing ``fn(client)`` over ESP32-S3 BLE HID.

        Returns ``(True, result)`` when handled by HID, or ``(False, None)``
        when unconfigured / WDA mode / auto-mode fallback after error.
        """
        if not esp32_hid_registry.should_use_hid(udid):
            return False, None
        client = esp32_hid_registry.get_client(udid)
        if client is None:
            return False, None
        try:
            return True, fn(client)
        except AppError as exc:
            esp32_hid_registry.invalidate(udid)
            if esp32_hid_registry.get_mode(udid) == "hid":
                raise
            _log.warning("ESP32-HID failed for %s (%s); falling back to WDA", udid[:8], exc.message)
            return False, None

    @staticmethod
    def _guard_zero_wda_fallback(udid: str, action: str = "") -> None:
        dev = state.get_device(udid)
        has_wda = bool(dev and getattr(dev, "local_wda_port", None))
        if (
            not has_wda
            and esp32_hid_registry.is_configured(udid)
            and esp32_hid_registry.get_mode(udid) != "wda"
        ):
            st = esp32_hid_registry.status(udid, refresh=False)
            if not st.get("online"):
                raise AppError(
                    ErrorCode.INTERNAL_ERROR,
                    "ESP32-HID 硬件板离线，请检查供电与 Wi-Fi 连接",
                    {"hid": st},
                )
            if not st.get("ble_connected"):
                name = st.get("ble_name") or "ESP32-HID"
                raise AppError(
                    ErrorCode.INTERNAL_ERROR,
                    f"ESP32-HID 蓝牙未连接，请在手机「设置 → 蓝牙」中连接 {name}",
                    {"hid": st},
                )
            raise AppError(
                ErrorCode.BAD_REQUEST,
                f"Zero-WDA/HID 模式不支持操作: {action or 'unknown'}",
                {"hid": st},
            )

    @classmethod
    def _try_hid_edge_swipe_back(cls, udid: str) -> bool:
        """iOS has no back key; the system back gesture is a rightward swipe from the left edge."""
        orient = cls._effective_hid_orientation(udid, {})
        hx1, hy1 = transform_hid_xy(0.02, 0.50, orient)
        hx2, hy2 = transform_hid_xy(0.78, 0.50, orient)
        handled, _ = cls._try_hid(
            udid,
            lambda c: c.swipe(hx1, hy1, hx2, hy2, duration_ms=250),
        )
        return handled

    def _resolve_normalized_point(self, udid: str, body: dict, xk: str, yk: str) -> Tuple[float, float]:
        """Resolve normalized (0..1, 0..1) coords without calling WDA."""
        nkx = "n" + xk
        nky = "n" + yk
        if body.get(nkx) is not None and body.get(nky) is not None:
            return (
                max(0.0, min(1.0, as_number(body[nkx], nkx))),
                max(0.0, min(1.0, as_number(body[nky], nky))),
            )
        x = as_number(body[xk], xk)
        y = as_number(body[yk], yk)
        dw, dh = body.get("display_width"), body.get("display_height")
        if dw and dh:
            dw_f = as_number(dw, "display_width")
            dh_f = as_number(dh, "display_height")
            ref_w, ref_h = 0.0, 0.0
            vw, vh = body.get("video_width"), body.get("video_height")
            if vw and vh:
                vw_f = as_number(vw, "video_width")
                vh_f = as_number(vh, "video_height")
                if vw_f > 0 and vh_f > 0:
                    ref_w, ref_h = vw_f, vh_f
            if not (ref_w > 0 and ref_h > 0):
                dev = state.get_device(udid)
                sw = float(getattr(dev, "screen_width", 0) or 0) if dev else 0.0
                sh = float(getattr(dev, "screen_height", 0) or 0) if dev else 0.0
                if sw > 0 and sh > 0 and sw != sh:
                    ref_w, ref_h = sw, sh
            if not (ref_w > 0 and ref_h > 0):
                ref_w, ref_h = dw_f, dh_f
            if min(dw_f, dh_f, ref_w, ref_h) > 0:
                scale = min(dw_f / ref_w, dh_f / ref_h)
                content_w = ref_w * scale
                content_h = ref_h * scale
                offset_x = (dw_f - content_w) / 2.0
                offset_y = (dh_f - content_h) / 2.0
                rel_x = max(0.0, min(content_w, x - offset_x))
                rel_y = max(0.0, min(content_h, y - offset_y))
                return (
                    max(0.0, min(1.0, rel_x / content_w)),
                    max(0.0, min(1.0, rel_y / content_h)),
                )
        dev = state.get_device(udid)
        sw = float(getattr(dev, "screen_width", 0) or 0) if dev else 0.0
        sh = float(getattr(dev, "screen_height", 0) or 0) if dev else 0.0
        if sw > 0 and sh > 0:
            return (max(0.0, min(1.0, x / sw)), max(0.0, min(1.0, y / sh)))
        return (0.5, 0.5)

    @staticmethod
    def _effective_hid_orientation(udid: str, body: dict) -> str:
        cfg_orient = esp32_hid_registry.get_orientation(udid)
        if cfg_orient != "auto":
            return cfg_orient
        vw, vh = body.get("video_width"), body.get("video_height")
        if vw and vh:
            try:
                vw_f, vh_f = float(vw), float(vh)
                if vw_f > 0 and vh_f > 0:
                    return "landscape_right" if vw_f > vh_f else "portrait"
            except (TypeError, ValueError):
                pass
        session = state.streams.get(udid)
        fs = getattr(session, "frame_size", (0, 0)) if session else (0, 0)
        if fs and fs[0] > 0 and fs[1] > 0:
            return "landscape_right" if fs[0] > fs[1] else "portrait"
        dev = state.get_device(udid)
        sw = int(getattr(dev, "screen_width", None) or 0) if dev else 0
        sh = int(getattr(dev, "screen_height", None) or 0) if dev else 0
        if sw > 0 and sh > 0:
            return "landscape_right" if sw > sh else "portrait"
        return "portrait"

    def tap(self, udid: str, body: dict, *, skip_sync: bool = False) -> dict:
        if body.get("nx") is None or body.get("ny") is None:
            require(body, "x", "y")
        nx, ny = self._resolve_normalized_point(udid, body, "x", "y")
        orient = self._effective_hid_orientation(udid, body)
        hx, hy = transform_hid_xy(nx, ny, orient)
        handled, _ = self._try_hid(udid, lambda c: c.tap(hx, hy))
        if handled:
            if not skip_sync and sync_service.get_slaves(udid):
                sync_service.fanout(udid, "tap", {"nx": nx, "ny": ny})
            return {"nx": round(nx, 4), "ny": round(ny, 4), "via": "hid"}
        self._guard_zero_wda_fallback(udid)
        controller = get_adapter().controller(udid)
        x, y = self._resolve_point(udid, controller, body, "x", "y")
        controller.tap(x, y)
        if not skip_sync and sync_service.get_slaves(udid):
            nx, ny = self._normalized_xy(udid, controller, x, y)
            sync_service.fanout(udid, "tap", {"nx": nx, "ny": ny})
        return {"x": x, "y": y}

    def swipe(self, udid: str, body: dict, *, skip_sync: bool = False) -> dict:
        if any(body.get(k) is None for k in ("nx1", "ny1", "nx2", "ny2")):
            require(body, "x1", "y1", "x2", "y2")
        duration = float(body.get("duration", 0.3) or 0.3)
        hold_end = float(body.get("hold_end", 0) or 0)
        nx1, ny1 = self._resolve_normalized_point(udid, body, "x1", "y1")
        nx2, ny2 = self._resolve_normalized_point(udid, body, "x2", "y2")
        orient = self._effective_hid_orientation(udid, body)
        hx1, hy1 = transform_hid_xy(nx1, ny1, orient)
        hx2, hy2 = transform_hid_xy(nx2, ny2, orient)
        handled, _ = self._try_hid(
            udid,
            lambda c: c.swipe(
                hx1, hy1, hx2, hy2,
                duration_ms=int(round(duration * 1000)),
                hold_end_ms=int(round(hold_end * 1000)) if hold_end > 0 else 0,
            ),
        )
        if handled:
            if not skip_sync and sync_service.get_slaves(udid):
                sync_service.fanout(udid, "swipe", {
                    "nx1": nx1, "ny1": ny1, "nx2": nx2, "ny2": ny2, "duration": duration,
                })
            return {
                "nx1": round(nx1, 4), "ny1": round(ny1, 4),
                "nx2": round(nx2, 4), "ny2": round(ny2, 4),
                "duration": duration, "via": "hid",
            }
        self._guard_zero_wda_fallback(udid)
        controller = get_adapter().controller(udid)
        x1, y1 = self._resolve_point(udid, controller, body, "x1", "y1")
        x2, y2 = self._resolve_point(udid, controller, body, "x2", "y2")
        if hold_end > 0:
            try:
                controller.swipe(x1, y1, x2, y2, duration, hold_end=hold_end)
            except TypeError:
                controller.swipe(x1, y1, x2, y2, duration)
        else:
            controller.swipe(x1, y1, x2, y2, duration)
        if not skip_sync and sync_service.get_slaves(udid):
            nx1, ny1 = self._normalized_xy(udid, controller, x1, y1)
            nx2, ny2 = self._normalized_xy(udid, controller, x2, y2)
            sync_service.fanout(udid, "swipe", {
                "nx1": nx1, "ny1": ny1, "nx2": nx2, "ny2": ny2, "duration": duration,
            })
        return {"x1": x1, "y1": y1, "x2": x2, "y2": y2, "duration": duration}

    def double_tap(self, udid: str, body: dict, *, skip_sync: bool = False) -> dict:
        if body.get("nx") is None or body.get("ny") is None:
            require(body, "x", "y")
        nx, ny = self._resolve_normalized_point(udid, body, "x", "y")
        orient = self._effective_hid_orientation(udid, body)
        hx, hy = transform_hid_xy(nx, ny, orient)
        handled, _ = self._try_hid(udid, lambda c: c.double_tap(hx, hy))
        if handled:
            if not skip_sync and sync_service.get_slaves(udid):
                sync_service.fanout(udid, "double_tap", {"nx": nx, "ny": ny})
            return {"nx": round(nx, 4), "ny": round(ny, 4), "via": "hid"}
        self._guard_zero_wda_fallback(udid)
        controller = get_adapter().controller(udid)
        x, y = self._resolve_point(udid, controller, body, "x", "y")
        controller.double_tap(x, y)
        if not skip_sync and sync_service.get_slaves(udid):
            nx, ny = self._normalized_xy(udid, controller, x, y)
            sync_service.fanout(udid, "double_tap", {"nx": nx, "ny": ny})
        return {"x": x, "y": y}

    @staticmethod
    def _resolve_hid_normalized_xy(udid: str, body: dict) -> Optional[Tuple[float, float]]:
        if body.get("nx") is not None and body.get("ny") is not None:
            nx, ny = float(body["nx"]), float(body["ny"])
        else:
            require(body, "x", "y")
            x, y = float(body["x"]), float(body["y"])
            dw = body.get("display_width")
            dh = body.get("display_height")
            if dw and dh and float(dw) > 0 and float(dh) > 0:
                nx, ny = x / float(dw), y / float(dh)
            else:
                dev = state.get_device(udid)
                sw = getattr(dev, "screen_width", None) if dev else None
                sh = getattr(dev, "screen_height", None) if dev else None
                if not (sw and sh and float(sw) > 0 and float(sh) > 0):
                    return None
                nx, ny = x / float(sw), y / float(sh)
        return max(0.0, min(1.0, nx)), max(0.0, min(1.0, ny))

    def _fanout_touch(
        self, udid: str, nx: float, ny: float, action: int, *, skip_sync: bool = False
    ) -> None:
        if skip_sync or not sync_service.get_slaves(udid):
            return
        now = time.monotonic()
        if action == 0:
            self._touch_starts[udid] = (nx, ny, now)
        elif action == 1:
            start = self._touch_starts.pop(udid, None)
            if start is not None:
                sx, sy, st = start
                dt = max(0.08, min(1.0, now - st))
                if math.hypot(nx - sx, ny - sy) < 0.03 and (now - st) < 0.45:
                    sync_service.fanout(udid, "tap", {"nx": nx, "ny": ny})
                else:
                    sync_service.fanout(
                        udid,
                        "swipe",
                        {"nx1": sx, "ny1": sy, "nx2": nx, "ny2": ny, "duration": dt},
                    )

    def touch(self, udid: str, body: dict, *, skip_sync: bool = False) -> dict:
        if body.get("nx") is None or body.get("ny") is None:
            require(body, "x", "y")
        action = int(body.get("action", 0))

        if esp32_hid_registry.should_use_hid(udid):
            nx, ny = self._resolve_normalized_point(udid, body, "x", "y")
            orient = self._effective_hid_orientation(udid, body)
            hx, hy = transform_hid_xy(nx, ny, orient)
            handled, _ = self._try_hid(udid, lambda c: c.touch(hx, hy, action))
            if handled:
                state.touch(udid)
                self._fanout_touch(udid, nx, ny, action, skip_sync=skip_sync)
                return {
                    "nx": round(nx, 4),
                    "ny": round(ny, 4),
                    "action": action,
                    "via": "esp32_hid",
                }

        session = state.streams.get(udid)
        transport = getattr(session, "transport", None) if session else None
        supports_fn = getattr(transport, "supports_hid_touch", None)
        if transport is not None and callable(supports_fn) and supports_fn():
            resolved = self._resolve_hid_normalized_xy(udid, body)
            if resolved is not None:
                nx, ny = resolved
                state.touch(udid)
                if transport.send_touch(nx, ny, action):
                    self._fanout_touch(udid, nx, ny, action, skip_sync=skip_sync)
                    return {
                        "nx": round(nx, 4),
                        "ny": round(ny, 4),
                        "action": action,
                        "via": "hid",
                    }

        self._guard_zero_wda_fallback(udid)
        controller = get_adapter().controller(udid)
        x, y = self._resolve_point(udid, controller, body, "x", "y")
        if hasattr(controller, "touch"):
            controller.touch(x, y, action)
        elif action == 1:
            controller.tap(x, y)
        if not skip_sync and sync_service.get_slaves(udid):
            nx, ny = self._normalized_xy(udid, controller, x, y)
            self._fanout_touch(udid, nx, ny, action, skip_sync=skip_sync)
        return {"x": x, "y": y, "action": action}

    def scroll(self, udid: str, body: dict) -> dict:
        if body.get("nx") is None or body.get("ny") is None:
            require(body, "x", "y")
        h_raw = float(body.get("h", body.get("h_delta", 0)) or 0)
        v_raw = float(body.get("v", body.get("v_delta", 0)) or 0)
        h_delta = h_raw * 300.0 if 0 < abs(h_raw) <= 10 else h_raw
        v_delta = v_raw * 300.0 if 0 < abs(v_raw) <= 10 else v_raw
        if esp32_hid_registry.should_use_hid(udid):
            nx, ny = self._resolve_normalized_point(udid, body, "x", "y")
            orient = self._effective_hid_orientation(udid, body)
            hx, hy = transform_hid_xy(nx, ny, orient)

            def _do_scroll(c):
                c.move(hx, hy, buttons=0)
                return c.scroll(v_delta, h_delta)

            handled, _ = self._try_hid(udid, _do_scroll)
            if handled:
                return {"nx": round(nx, 4), "ny": round(ny, 4), "h": h_delta, "v": v_delta, "via": "hid"}
        self._guard_zero_wda_fallback(udid)
        controller = get_adapter().controller(udid)
        x, y = self._resolve_point(udid, controller, body, "x", "y")
        if hasattr(controller, "scroll"):
            controller.scroll(x, y, h_delta, v_delta)
        return {"x": x, "y": y, "h": h_delta, "v": v_delta}

    def long_press(self, udid: str, body: dict, *, skip_sync: bool = False) -> dict:
        if body.get("nx") is None or body.get("ny") is None:
            require(body, "x", "y")
        duration = float(body.get("duration", 0.8) or 0.8)
        nx, ny = self._resolve_normalized_point(udid, body, "x", "y")
        orient = self._effective_hid_orientation(udid, body)
        hx, hy = transform_hid_xy(nx, ny, orient)
        handled, _ = self._try_hid(
            udid, lambda c: c.long_press(hx, hy, duration_ms=int(round(duration * 1000)))
        )
        if handled:
            if not skip_sync and sync_service.get_slaves(udid):
                sync_service.fanout(udid, "long_press", {"nx": nx, "ny": ny, "duration": duration})
            return {"nx": round(nx, 4), "ny": round(ny, 4), "duration": duration, "via": "hid"}
        self._guard_zero_wda_fallback(udid)
        controller = get_adapter().controller(udid)
        x, y = self._resolve_point(udid, controller, body, "x", "y")
        controller.long_press(x, y, duration)
        if not skip_sync and sync_service.get_slaves(udid):
            nx, ny = self._normalized_xy(udid, controller, x, y)
            sync_service.fanout(udid, "long_press", {"nx": nx, "ny": ny, "duration": duration})
        return {"x": x, "y": y, "duration": duration}

    @staticmethod
    def alert(udid: str) -> dict:
        controller = get_adapter().controller(udid)
        text = controller.alert_text()
        return {
            "present": text is not None,
            "text": text or "",
            "buttons": controller.alert_buttons() if text is not None else [],
        }

    @staticmethod
    def alert_action(udid: str, action: str) -> dict:
        action = (action or "").strip().lower()
        controller = get_adapter().controller(udid)
        if action == "accept":
            controller.alert_accept()
        elif action == "dismiss":
            controller.alert_dismiss()
        else:
            raise AppError(ErrorCode.BAD_REQUEST, f"unknown alert action '{action}' (accept/dismiss)")
        return {"action": action}

    @classmethod
    def _paste_via_hid(
        cls,
        udid: str,
        text: str,
        *,
        skip_sync: bool = False,
        paste_delay: float = 0.6,
    ) -> Optional[dict]:
        """Put text on pasteboard (WDA when available, else macOS Universal Clipboard) and send Cmd+V."""
        dev = state.get_device(udid)
        has_wda = bool(dev and getattr(dev, "local_wda_port", None))
        paste_via = ""
        clipboard_method: Optional[str] = None
        clipboard_error: Optional[str] = None
        clipboard_verified: Optional[bool] = None
        if has_wda:
            try:
                get_adapter().controller(udid).set_pasteboard(text)
                paste_via = "hid_wda_paste"
                clipboard_method = "wda_pasteboard"
                clipboard_verified = True
            except Exception as exc:
                clipboard_error = f"set_pasteboard: {exc.__class__.__name__}: {exc}"
                _log.info("WDA pasteboard unavailable for %s (%s); trying host clipboard", udid[:8], exc)
        if not paste_via and set_host_clipboard(text):
            time.sleep(max(0.1, min(3.0, float(paste_delay))))
            paste_via = "hid_host_paste"
            clipboard_method = "host_clipboard"
            # Universal Clipboard sync to the phone is async and unverifiable from the host.
            clipboard_verified = False
        if not paste_via:
            return None
        handled, _ = cls._try_hid(udid, lambda c: c.key("paste"))
        if handled:
            if not skip_sync and sync_service.get_slaves(udid):
                sync_service.fanout(udid, "input_text", {"text": text})
            return {
                "length": len(text),
                "via": paste_via,
                "clipboard_method": clipboard_method,
                "clipboard_error": clipboard_error,
                "clipboard_verified": clipboard_verified,
            }
        return None

    @classmethod
    def input_text(cls, udid: str, body: dict, *, skip_sync: bool = False) -> dict:
        require(body, "text")
        text = str(body["text"])
        method = str(body.get("method") or "keystroke").strip().lower()
        paste_delay = float(body.get("paste_delay") if body.get("paste_delay") is not None else 0.6)
        if esp32_hid_registry.should_use_hid(udid):
            if method == "paste":
                res = cls._paste_via_hid(udid, text, skip_sync=skip_sync, paste_delay=paste_delay)
                if res is not None:
                    return res
            else:
                if is_pure_ascii_hid(text):
                    handled, hid_res = cls._try_hid(udid, lambda c: c.input_text(text))
                    if handled:
                        if not skip_sync and sync_service.get_slaves(udid):
                            sync_service.fanout(udid, "input_text", {"text": text})
                        out = {"length": len(text), "via": "hid"}
                        if isinstance(hid_res, dict):
                            out["sent"] = hid_res.get("sent")
                            out["expected"] = hid_res.get("expected")
                            out["partial"] = bool(hid_res.get("partial"))
                        return out
                else:
                    pinyin = text_to_pinyin_keystrokes(text)
                    if pinyin:
                        handled, hid_res = cls._try_hid(udid, lambda c: c.input_text(pinyin))
                        if handled:
                            if not skip_sync and sync_service.get_slaves(udid):
                                sync_service.fanout(udid, "input_text", {"text": text})
                            out = {"length": len(text), "via": "hid_pinyin", "pinyin": pinyin}
                            if isinstance(hid_res, dict):
                                out["sent"] = hid_res.get("sent")
                                out["expected"] = hid_res.get("expected")
                                out["partial"] = bool(hid_res.get("partial"))
                            return out
                    res = cls._paste_via_hid(udid, text, skip_sync=skip_sync)
                    if res is not None:
                        return res
        cls._guard_zero_wda_fallback(udid)
        controller = get_adapter().controller(udid)
        controller.input_text(text)
        if not skip_sync and sync_service.get_slaves(udid):
            sync_service.fanout(udid, "input_text", {"text": text})
        return {"length": len(text)}

    # Keyboard keys → the control chars WDA's /wda/keys understands (and Android
    # AdbClient translates back to keyevents; Android nav keys map directly).
    _KEYS = {"backspace": "\b", "delete": "\b", "enter": "\n", "return": "\n",
             "tab": "\t", "space": " "}
    _NAV_KEYS = {"back", "home", "recent", "appswitch"}
    _HID_KEYS = {
        "backspace", "delete", "enter", "return", "tab", "space",
        "escape", "esc", "up", "down", "left", "right",
        "switch_lang", "globe", "capslock", "spotlight",
        "new", "paste", "copy", "cut", "selectall", "undo",
        "menu", "wake", "home", "recent", "appswitch", "lock",
    }

    @classmethod
    def key(cls, udid: str, name: str, *, skip_sync: bool = False) -> dict:
        name = (name or "").strip().lower()
        if esp32_hid_registry.should_use_hid(udid):
            if name in cls._HID_KEYS:
                hid_name = "menu" if name == "home" else name
                handled, _ = cls._try_hid(udid, lambda c: c.key(hid_name))
                if handled:
                    if not skip_sync and sync_service.get_slaves(udid):
                        sync_service.fanout(udid, "key", {"name": name})
                    return {"key": name, "via": "hid"}
            elif name == "back":
                if cls._try_hid_edge_swipe_back(udid):
                    if not skip_sync and sync_service.get_slaves(udid):
                        sync_service.fanout(udid, "key", {"name": name})
                    return {"ok": True, "method": "hid_edge_swipe", "key": "back"}
        if name in cls._NAV_KEYS:
            cls._guard_zero_wda_fallback(udid, action=f"key:{name}")
            get_adapter().controller(udid).press_button(name)
            if not skip_sync and sync_service.get_slaves(udid):
                sync_service.fanout(udid, "key", {"name": name})
            return {"key": name}
        ch = cls._KEYS.get(name)
        if ch is None:
            raise AppError(ErrorCode.BAD_REQUEST,
                           f"unknown key '{name}' (backspace/enter/tab/space/back/home/recent)")
        cls._guard_zero_wda_fallback(udid, action=f"key:{name}")
        get_adapter().controller(udid).input_text(ch)
        if not skip_sync and sync_service.get_slaves(udid):
            sync_service.fanout(udid, "key", {"name": name})
        return {"key": name}

    # Hardware buttons. Keys are the public (UI) names; values map to WDA or AndroidController.
    _PRESS = {"volumeup": "volumeUp", "volumedown": "volumeDown", "snapshot": "snapshot"}
    _DIRECT_BUTTONS = {"back", "recent", "appswitch", "power", "wake", "sleep", "rotate", "menu"}
    _HID_BUTTON_MAP = {
        "home": "menu",
        "lock": "lock",
        "power": "power",
        "sleep": "power",
        "volumeup": "volumeup",
        "volumedown": "volumedown",
        "recent": "appswitch",
        "appswitch": "appswitch",
        "menu": "menu",
        "switch_lang": "switch_lang",
    }

    @classmethod
    def button(cls, udid: str, name: str, *, skip_sync: bool = False) -> dict:
        name = (name or "").strip().lower()
        if esp32_hid_registry.should_use_hid(udid):
            if name in ("wake", "unlock"):
                handled, _ = cls._try_hid(udid, lambda c: c.wake_and_unlock())
                if handled:
                    if not skip_sync and sync_service.get_slaves(udid):
                        sync_service.fanout(udid, "button", {"name": name})
                    return {"button": name, "via": "hid"}
            if name == "back":
                if cls._try_hid_edge_swipe_back(udid):
                    if not skip_sync and sync_service.get_slaves(udid):
                        sync_service.fanout(udid, "button", {"name": name})
                    return {"ok": True, "method": "hid_edge_swipe", "key": "back", "button": "back"}
            else:
                hid_key = cls._HID_BUTTON_MAP.get(name)
                if hid_key is not None:
                    handled, _ = cls._try_hid(udid, lambda c: c.key(hid_key))
                    if handled:
                        if not skip_sync and sync_service.get_slaves(udid):
                            sync_service.fanout(udid, "button", {"name": name})
                        return {"button": name, "via": "hid"}
        cls._guard_zero_wda_fallback(udid, action=f"button:{name}")
        controller = get_adapter().controller(udid)
        if name == "home":
            controller.home()
        elif name == "lock":
            controller.lock()
        elif name == "unlock":
            controller.unlock()
        elif name in cls._PRESS:
            controller.press_button(cls._PRESS[name])
        elif name in cls._DIRECT_BUTTONS:
            controller.press_button(name)
        else:
            raise AppError(
                ErrorCode.BAD_REQUEST,
                f"unknown button '{name}' (home/back/recent/lock/unlock/power/wake/rotate/volumeup/volumedown)",
            )
        if name == "rotate":
            cls._refresh_geometry(udid, controller)
        if not skip_sync and sync_service.get_slaves(udid):
            sync_service.fanout(udid, "button", {"name": name})
        return {"button": name}

    @staticmethod
    def hid_status(udid: str, *, refresh: bool = False) -> dict:
        return esp32_hid_registry.status(udid, refresh=refresh)

    @staticmethod
    def set_hid_mode(udid: str, mode: str) -> dict:
        return esp32_hid_registry.set_mode(udid, mode)

    @staticmethod
    def set_hid_orientation(udid: str, orientation: str) -> dict:
        return esp32_hid_registry.set_orientation(udid, orientation)

    @classmethod
    def hid_heal(
        cls,
        udid: str,
        *,
        full: bool = True,
        refresh_zoom: bool = True,
        verify_touch: bool = True,
        retest_point: Any = None,
        probe_mode: str = "system",
        wait_s: float = 0.45,
        caller_app: Optional[str] = None,
        _from_ladder: bool = False,
    ) -> dict:
        """Hands-free ESP32-HID self-heal: release stuck inputs, refresh Zoom gate,
        reconnect BLE, and (by default) execute a harmless real touch retest so
        BLE-only recovery can never report a false ``ok: true``."""
        client = esp32_hid_registry.get_client(udid)
        if client is None:
            raise AppError(
                ErrorCode.BAD_REQUEST,
                f"Device {udid} has no ESP32-HID board configured",
            )
        steps: list[dict] = []

        # Step A: release any stuck touch / keyboard / consumer report
        try:
            client.release_all()
            steps.append({"step": "release_all", "ok": True})
        except AppError as exc:
            steps.append({"step": "release_all", "ok": False, "detail": exc.message})

        # Step B: refresh iOS Zoom (1x) digitizer gate & keep AssistiveTouch off
        if refresh_zoom:
            try:
                adapter = get_adapter(udid)
                if hasattr(adapter, "accessibility"):
                    try:
                        adapter.accessibility(udid, "assistivetouch", "disable")
                    except Exception:  # noqa: BLE001 — best-effort
                        pass
                    adapter.accessibility(udid, "zoom", "disable")
                    time.sleep(0.45)
                    adapter.accessibility(udid, "zoom", "enable")
                    steps.append({"step": "zoom_refresh", "ok": True})
                else:
                    steps.append({"step": "zoom_refresh", "ok": False, "detail": "unsupported_adapter"})
            except Exception as exc:  # noqa: BLE001 — continue to BLE reconnect
                steps.append({"step": "zoom_refresh", "ok": False, "detail": str(exc)})

        def _poll_ready(max_wait: float = 7.0) -> dict:
            deadline = time.monotonic() + max_wait
            last_st: dict = {}
            while time.monotonic() < deadline:
                time.sleep(0.5)
                esp32_hid_registry.invalidate(udid)
                last_st = esp32_hid_registry.status(udid, refresh=True)
                if last_st.get("online") and last_st.get("ble_connected") and last_st.get("ble_encrypted"):
                    return last_st
            return last_st

        # Step C: graceful BLE reconnect (escalate to bond-preserving reboot if needed)
        cur_st = esp32_hid_registry.status(udid, refresh=True)
        if full or not cur_st.get("ble_connected"):
            reconnected = False
            try:
                client.ble_reconnect(delay_ms=1200)
                st_after = _poll_ready(7.0)
                reconnected = bool(st_after.get("online") and st_after.get("ble_connected"))
                steps.append({"step": "ble_reconnect", "ok": reconnected})
            except AppError as exc:
                steps.append({"step": "ble_reconnect", "ok": False, "detail": exc.message})

            if not reconnected:
                try:
                    try:
                        client.reboot()
                    except AppError:
                        # Fallback for 2.0-touch-ota boards without /reboot
                        ble_name = str(cur_st.get("ble_name") or "").strip()
                        if not ble_name:
                            raise
                        client._request(
                            "POST",
                            "/rename",
                            {"ble_name": ble_name, "clear_bonds": False},
                        )
                    st_rb = _poll_ready(8.0)
                    steps.append({
                        "step": "reboot_fallback",
                        "ok": bool(st_rb.get("online") and st_rb.get("ble_connected")),
                    })
                except AppError as exc:
                    steps.append({"step": "reboot_fallback", "ok": False, "detail": exc.message})

        esp32_hid_registry.invalidate(udid)
        final_st = esp32_hid_registry.status(udid, refresh=True)
        hid_ok = bool(final_st.get("online") and final_st.get("ble_connected"))
        ble_ok = bool(final_st.get("ble_connected"))

        from services.touch_recovery import TouchStatus, touch_recovery_service

        if not verify_touch:
            return {
                "ok": hid_ok,
                "hid_ok": hid_ok,
                "ble_ok": ble_ok,
                "touch_verified": None,
                "status": TouchStatus.OK.value if hid_ok else TouchStatus.DEVICE_TOUCH_DEAD.value,
                "steps": steps,
                "hid": final_st,
            }

        if not hid_ok:
            retest_skipped = {"skipped": True, "reason": "hid_not_connected", "changed": False}
            steps.append({"step": "touch_retest", "ok": False, "skipped": True, "reason": "hid_not_connected"})
            if not _from_ladder:
                fg = cls.get_foreground_app(udid, caller_app=caller_app)
                touch_recovery_service.write_diagnostic_log(
                    udid=udid,
                    app=fg,
                    diagnosis_status=TouchStatus.DEVICE_TOUCH_DEAD.value,
                    heal_before_retest={"hid_ok": False, "ble_ok": ble_ok},
                    heal_after_retest=retest_skipped,
                    ladder_steps=steps,
                    recovered_at_step=None,
                    final_status=TouchStatus.DEVICE_TOUCH_DEAD.value,
                    needs_human=False,
                    manual_action=None,
                )
            return {
                "ok": False,
                "hid_ok": False,
                "ble_ok": ble_ok,
                "touch_verified": False,
                "status": TouchStatus.DEVICE_TOUCH_DEAD.value,
                "steps": steps,
                "hid": final_st,
                "retest": retest_skipped,
            }

        # Step D: mandatory harmless real touch retest (never report fake ok)
        retest = touch_recovery_service.run_touch_retest(
            udid,
            retest_point=retest_point,
            probe_mode=probe_mode,
            wait_s=wait_s,
            stage="heal_retest",
        )
        if retest.get("blocked"):
            return {
                **retest,
                "hid_ok": hid_ok,
                "ble_ok": ble_ok,
                "touch_verified": False,
                "steps": steps,
                "hid": final_st,
            }

        pub_retest = {k: v for k, v in retest.items() if k != "after_bytes"}
        touch_verified = bool(retest.get("ok") and retest.get("changed") and not retest.get("stale"))
        status = str(
            retest.get("status")
            or (TouchStatus.OK.value if touch_verified else TouchStatus.HEAL_RETEST_FAILED.value)
        )
        steps.append({
            "step": "touch_retest",
            "ok": touch_verified,
            "status": status,
            "probe": pub_retest.get("probe"),
            "changed": bool(pub_retest.get("changed")),
            "diff_score": pub_retest.get("diff_score"),
        })
        if touch_verified:
            touch_recovery_service.reset_failure_streak(udid)
        elif not _from_ladder:
            fg = cls.get_foreground_app(udid, caller_app=caller_app)
            touch_recovery_service.write_diagnostic_log(
                udid=udid,
                app=fg,
                diagnosis_status=status,
                heal_before_retest={"hid_ok": hid_ok, "ble_ok": ble_ok},
                heal_after_retest=pub_retest,
                ladder_steps=steps,
                recovered_at_step=None,
                final_status=status,
                needs_human=False,
                manual_action=None,
            )

        return {
            "ok": bool(hid_ok and touch_verified),
            "hid_ok": hid_ok,
            "ble_ok": ble_ok,
            "touch_verified": touch_verified,
            "status": status,
            "steps": steps,
            "hid": final_st,
            "retest": pub_retest,
        }

    @staticmethod
    def hid_unlock(udid: str, passcode: str = "") -> dict:
        client = esp32_hid_registry.get_client(udid)
        if client is None:
            raise AppError(
                ErrorCode.BAD_REQUEST,
                f"Device {udid} has no ESP32-HID board configured",
            )
        res = client.wake_and_unlock(passcode)
        return res

    @staticmethod
    def hid_combo(udid: str, modifiers: list, key: str, hold_ms: int = 40) -> dict:
        client = esp32_hid_registry.get_client(udid)
        if client is None:
            raise AppError(
                ErrorCode.BAD_REQUEST,
                f"Device {udid} has no ESP32-HID board configured",
            )
        if not (key or "").strip():
            raise AppError(ErrorCode.BAD_REQUEST, "Missing required field: key")
        return client.combo(list(modifiers or []), str(key), hold_ms=int(hold_ms or 40))

    @staticmethod
    def _refresh_geometry(udid: str, controller) -> None:
        dev = state.get_device(udid)
        if not dev:
            return
        try:
            w, h = controller.get_window_size()
            orient = controller.get_orientation()
            if (w and h and (dev.screen_width != w or dev.screen_height != h)) or (
                orient and dev.orientation != orient
            ):
                if w and h:
                    dev.screen_width, dev.screen_height = int(w), int(h)
                if orient:
                    dev.orientation = orient
                from services.event_bus import emit

                emit("devices:changed", {"reason": "rotated", "udid": udid})
        except Exception:
            pass

    @staticmethod
    def accessibility(udid: str, feature: str, action: str = "toggle") -> dict:
        return get_adapter().accessibility(udid, feature, action)

    @staticmethod
    def set_clipboard(udid: str, text: str) -> dict:
        dev = state.get_device(udid)
        if (not dev or not getattr(dev, "local_wda_port", None)) and esp32_hid_registry.is_configured(udid):
            if set_host_clipboard(text):
                return {"length": len(text), "via": "host_clipboard"}
        get_adapter().controller(udid).set_pasteboard(text)
        return {"length": len(text)}

    @staticmethod
    def get_clipboard(udid: str) -> dict:
        # iOS returns empty when WDA isn't foreground; flag that so the UI can
        # explain instead of looking broken.
        text = get_adapter().controller(udid).get_pasteboard()
        return {"text": text, "available": bool(text)}

    @staticmethod
    def _stream_latest_frame_info(
        udid: str, max_age: float = 5.0
    ) -> Optional[Tuple[bytes, Optional[int], Optional[float]]]:
        session = state.streams.get(udid)
        if session is None:
            return None
        info_getter = getattr(session, "latest_frame_info", None)
        if callable(info_getter):
            try:
                info = info_getter(max_age=max_age)
                if info is not None:
                    return info[0], int(info[1]), float(info[2])
                return None
            except Exception:  # noqa: BLE001 — best-effort fallback
                return None
        getter = getattr(session, "latest_jpeg", None)
        if not callable(getter):
            return None
        try:
            jpeg = getter(max_age=max_age)
            if jpeg is None:
                return None
            seq = getattr(session, "frame_seq", None)
            ts = getattr(session, "_latest_ts", None)
            return jpeg, (int(seq) if seq is not None else None), (float(ts) if ts is not None else None)
        except Exception:  # noqa: BLE001 — best-effort fallback
            return None

    @classmethod
    def _stream_latest_jpeg(cls, udid: str, max_age: float = 5.0):
        info = cls._stream_latest_frame_info(udid, max_age=max_age)
        return info[0] if info is not None else None

    @classmethod
    def screenshot(cls, udid: str, as_base64: bool = True, *, prefer_stream: bool = False) -> dict:
        from utils.image_utils import to_jpeg

        def _pack(
            jpeg: bytes,
            source: str,
            frame_seq: Optional[int] = None,
            frame_ts: Optional[float] = None,
        ) -> dict:
            if as_base64:
                return {"image": to_data_url(jpeg), "mime": "image/jpeg", "source": source}
            res: Dict[str, Any] = {"bytes": jpeg, "source": source}
            if frame_seq is not None:
                res["frame_seq"] = frame_seq
            if frame_ts is not None:
                res["frame_ts"] = frame_ts
            return res

        dev = state.get_device(udid)
        zero_wda = bool(
            (not dev or not getattr(dev, "local_wda_port", None))
            and esp32_hid_registry.is_configured(udid)
        )
        eff_prefer_stream = prefer_stream or zero_wda

        tried_stream = False
        if eff_prefer_stream:
            tried_stream = True
            info = cls._stream_latest_frame_info(udid)
            if info:
                return _pack(info[0], "stream", info[1], info[2])
            if zero_wda and udid not in state.streams:
                # Lazily bring up AVFoundation stream so Zero-WDA agents get a live frame.
                try:
                    from services.ios_stream_service import IOSStreamService

                    IOSStreamService(get_adapter().config).start_stream(udid, provider="avfoundation")
                    deadline = time.monotonic() + 3.5
                    while time.monotonic() < deadline:
                        info = cls._stream_latest_frame_info(udid)
                        if info:
                            return _pack(info[0], "stream", info[1], info[2])
                        time.sleep(0.15)
                except Exception as exc:  # noqa: BLE001 — fall through cleanly
                    _log.info("Zero-WDA auto-stream for %s failed: %s", udid[:8], exc)
            if zero_wda:
                raise AppError(
                    ErrorCode.SCREEN_PROVIDER_FAILED,
                    "Zero-WDA live stream frame not ready yet",
                )

        try:
            controller = get_adapter().controller(udid)
            png = controller.screenshot()
            return _pack(to_jpeg(png), "wda")
        except Exception:
            if not tried_stream:
                info = cls._stream_latest_frame_info(udid)
                if info:
                    return _pack(info[0], "stream", info[1], info[2])
            raise

    # ── per-device foreground app cache ──────────────────────────────
    @classmethod
    def set_foreground_app(cls, udid: str, bundle_id: str) -> None:
        bid = str(bundle_id or "").strip()
        if not bid:
            return
        with cls._foreground_lock:
            cls._foreground_apps[udid] = bid

    @classmethod
    def clear_foreground_app(cls, udid: str, bundle_id: Optional[str] = None) -> None:
        with cls._foreground_lock:
            if bundle_id is None:
                cls._foreground_apps.pop(udid, None)
                return
            cur = cls._foreground_apps.get(udid)
            if cur and cur == str(bundle_id).strip():
                cls._foreground_apps.pop(udid, None)

    @classmethod
    def get_foreground_app(cls, udid: str, caller_app: Optional[str] = None) -> dict:
        explicit = str(caller_app or "").strip()
        if explicit:
            cls.set_foreground_app(udid, explicit)
            return {"bundle_id": explicit, "source": "caller"}

        dev = state.get_device(udid)
        if dev and getattr(dev, "local_wda_port", None):
            try:
                info = get_adapter().controller(udid).active_app_info()
                if isinstance(info, dict):
                    bid = str(
                        info.get("bundleId")
                        or info.get("bundle_id")
                        or info.get("package")
                        or ""
                    ).strip()
                    if bid:
                        cls.set_foreground_app(udid, bid)
                        return {"bundle_id": bid, "source": "wda"}
            except Exception:  # noqa: BLE001 — fall through to cache
                pass

        with cls._foreground_lock:
            cached = cls._foreground_apps.get(udid, "")
        if cached:
            return {"bundle_id": cached, "source": "cache"}
        return {"bundle_id": "", "source": "unknown"}

    @staticmethod
    def _resolve_goios(udid: str):
        """Return an available GoIOS instance for ``udid`` if configured, else None."""
        from services.adapter_registry import AdapterRegistry

        try:
            adapter = get_adapter()
        except Exception:  # noqa: BLE001
            return None
        target = adapter
        if isinstance(adapter, AdapterRegistry):
            try:
                target = adapter.adapter_for(udid)
            except Exception:  # noqa: BLE001
                target = adapter
        if getattr(target, "platform", "ios") == "android":
            return None
        if not getattr(target, "use_goios", True):
            return None
        goios = getattr(target, "goios", None)
        if goios is None:
            return None
        try:
            if not goios.is_available():
                return None
        except Exception:  # noqa: BLE001
            return None
        return goios

    @staticmethod
    def _spotlight_query(bundle_id: str, app_name: Optional[str] = None) -> str:
        if app_name and str(app_name).strip():
            return str(app_name).strip()
        bid = str(bundle_id or "").strip()
        if "." in bid:
            tail = bid.rsplit(".", 1)[-1].strip()
            if tail:
                return tail
        return bid

    @classmethod
    def _hid_launch_fallback(
        cls, udid: str, bundle_id: str, *, app_name: Optional[str] = None
    ) -> Optional[dict]:
        if not esp32_hid_registry.should_use_hid(udid) or esp32_hid_registry.get_client(udid) is None:
            return None
        query = cls._spotlight_query(bundle_id, app_name=app_name)
        try:
            try:
                cls.hid_combo(udid, ["cmd"], "h", hold_ms=40)
            except Exception:  # noqa: BLE001
                cls.key(udid, "home")
            time.sleep(0.25)
            try:
                cls.key(udid, "spotlight")
            except Exception:  # noqa: BLE001
                cls.hid_combo(udid, ["cmd"], "space", hold_ms=40)
            time.sleep(0.25)
            if query:
                cls.input_text(udid, {"text": query})
                time.sleep(0.2)
                cls.key(udid, "enter")
            cls.set_foreground_app(udid, bundle_id)
            return {"bundle_id": bundle_id, "method": "hid_fallback", "query": query}
        except Exception as exc:  # noqa: BLE001
            _log.warning("HID Spotlight launch fallback failed for %s (%s): %s", udid[:8], bundle_id, exc)
            return None

    @classmethod
    def _hid_terminate_fallback(cls, udid: str, bundle_id: str) -> Optional[dict]:
        if not esp32_hid_registry.should_use_hid(udid) or esp32_hid_registry.get_client(udid) is None:
            return None
        try:
            try:
                cls.hid_combo(udid, ["cmd"], "h", hold_ms=40)
            except Exception:  # noqa: BLE001
                cls.key(udid, "home")
            cls.clear_foreground_app(udid, bundle_id)
            return {"bundle_id": bundle_id, "method": "hid_fallback", "backgrounded": True}
        except Exception as exc:  # noqa: BLE001
            _log.warning("HID home fallback for close_app failed for %s (%s): %s", udid[:8], bundle_id, exc)
            return None

    @classmethod
    def launch_app(
        cls,
        udid: str,
        bundle_id: str,
        *,
        kill_existing: bool = False,
        app_name: Optional[str] = None,
    ) -> dict:
        dev = state.get_device(udid)
        is_android = bool(dev and getattr(dev, "platform", "") == "android")
        has_wda = bool(dev and getattr(dev, "local_wda_port", None))
        is_zero_wda = bool((not has_wda) and (not is_android) and esp32_hid_registry.is_configured(udid))

        if is_android or has_wda:
            get_adapter().controller(udid).launch_app(bundle_id)
            cls.set_foreground_app(udid, bundle_id)
            return {"bundle_id": bundle_id, "method": "adb" if is_android else "wda"}

        orig_err: Optional[AppError] = None
        if not is_zero_wda:
            try:
                get_adapter().controller(udid).launch_app(bundle_id)
                cls.set_foreground_app(udid, bundle_id)
                return {"bundle_id": bundle_id, "method": "wda"}
            except AppError as exc:
                if exc.code != ErrorCode.WDA_NOT_RUNNING:
                    raise
                orig_err = exc

        goios = cls._resolve_goios(udid)
        goios_err = ""
        if goios is not None:
            ok, msg = goios.launch_app(udid, bundle_id, kill_existing=kill_existing)
            if ok:
                cls.set_foreground_app(udid, bundle_id)
                return {
                    "bundle_id": bundle_id,
                    "method": "go_ios_kill_existing" if kill_existing else "go_ios",
                }
            goios_err = msg

        hid_res = cls._hid_launch_fallback(udid, bundle_id, app_name=app_name)
        if hid_res is not None:
            return hid_res

        if orig_err is not None:
            raise orig_err
        if goios_err:
            raise AppError(
                ErrorCode.INTERNAL_ERROR,
                f"Failed to launch {bundle_id} via go-ios: {goios_err}",
                {"bundle_id": bundle_id, "detail": goios_err},
            )
        raise AppError(
            ErrorCode.WDA_NOT_RUNNING,
            f"Device {udid} is not connected (no WDA port and no go-ios/HID launch route).",
        )

    @classmethod
    def terminate_app(cls, udid: str, bundle_id: str) -> dict:
        dev = state.get_device(udid)
        is_android = bool(dev and getattr(dev, "platform", "") == "android")
        has_wda = bool(dev and getattr(dev, "local_wda_port", None))
        is_zero_wda = bool((not has_wda) and (not is_android) and esp32_hid_registry.is_configured(udid))

        if is_android or has_wda:
            get_adapter().controller(udid).terminate_app(bundle_id)
            cls.clear_foreground_app(udid, bundle_id)
            return {"bundle_id": bundle_id, "method": "adb" if is_android else "wda"}

        orig_err: Optional[AppError] = None
        if not is_zero_wda:
            try:
                get_adapter().controller(udid).terminate_app(bundle_id)
                cls.clear_foreground_app(udid, bundle_id)
                return {"bundle_id": bundle_id, "method": "wda"}
            except AppError as exc:
                if exc.code != ErrorCode.WDA_NOT_RUNNING:
                    raise
                orig_err = exc

        goios = cls._resolve_goios(udid)
        goios_err = ""
        if goios is not None:
            ok, msg = goios.kill_app(udid, bundle_id)
            if ok:
                cls.clear_foreground_app(udid, bundle_id)
                return {"bundle_id": bundle_id, "method": "go_ios"}
            goios_err = msg

        hid_res = cls._hid_terminate_fallback(udid, bundle_id)
        if hid_res is not None:
            return hid_res

        if orig_err is not None:
            raise orig_err
        if goios_err:
            raise AppError(
                ErrorCode.INTERNAL_ERROR,
                f"Failed to terminate {bundle_id} via go-ios: {goios_err}",
                {"bundle_id": bundle_id, "detail": goios_err},
            )
        raise AppError(
            ErrorCode.WDA_NOT_RUNNING,
            f"Device {udid} is not connected (no WDA port and no go-ios/HID terminate route).",
        )

    @classmethod
    def restart_app(
        cls,
        udid: str,
        bundle_id: str,
        *,
        app_name: Optional[str] = None,
    ) -> dict:
        """Restart an app cleanly across WDA, Android, Zero-WDA go-ios, and HID fallback."""
        dev = state.get_device(udid)
        is_android = bool(dev and getattr(dev, "platform", "") == "android")
        has_wda = bool(dev and getattr(dev, "local_wda_port", None))

        if is_android or has_wda:
            ctrl = get_adapter().controller(udid)
            try:
                ctrl.terminate_app(bundle_id)
            except Exception:  # noqa: BLE001 — app may already be stopped
                pass
            time.sleep(0.25)
            ctrl.launch_app(bundle_id)
            cls.set_foreground_app(udid, bundle_id)
            return {
                "bundle_id": bundle_id,
                "method": "adb" if is_android else "wda",
                "restarted": True,
            }

        goios = cls._resolve_goios(udid)
        goios_err = ""
        if goios is not None:
            ok, msg = goios.launch_app(udid, bundle_id, kill_existing=True)
            if ok:
                cls.set_foreground_app(udid, bundle_id)
                return {
                    "bundle_id": bundle_id,
                    "method": "go_ios_kill_existing",
                    "restarted": True,
                }
            # Fallback: explicit kill + launch
            try:
                goios.kill_app(udid, bundle_id)
            except Exception:  # noqa: BLE001
                pass
            time.sleep(0.25)
            ok2, msg2 = goios.launch_app(udid, bundle_id, kill_existing=False)
            if ok2:
                cls.set_foreground_app(udid, bundle_id)
                return {
                    "bundle_id": bundle_id,
                    "method": "go_ios_kill_launch",
                    "restarted": True,
                }
            goios_err = msg2 or msg

        hid_res = cls._hid_launch_fallback(udid, bundle_id, app_name=app_name)
        if hid_res is not None:
            return {**hid_res, "restarted": True}

        if goios_err:
            raise AppError(
                ErrorCode.INTERNAL_ERROR,
                f"Failed to restart {bundle_id} via go-ios: {goios_err}",
                {"bundle_id": bundle_id, "detail": goios_err},
            )
        raise AppError(
            ErrorCode.WDA_NOT_RUNNING,
            f"Device {udid} is not connected (no WDA port and no go-ios/HID restart route).",
        )


ios_control_service = IOSControlService()
