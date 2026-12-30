"""Touch failure layered diagnosis, post-heal real retest, 3-step auto-recovery
ladder, structured JSONL diagnostics, and screen-guard precheck hook.

Shared status contract (TASK-1 + TASK-2):
  ok | unchanged | recovered | device_touch_dead | app_touch_dead |
  page_frozen | stream_stale | heal_retest_failed |
  locked | system_popup | update_popup_dismissed
"""

from __future__ import annotations

import json
import os
import threading
import time
from contextlib import suppress
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from ios.esp32_hid import esp32_hid_registry
from services.runtime_state import state
from utils.app_errors import AppError
from utils.image_utils import image_diff_metrics
from utils.logging_setup import get_logger

_log = get_logger(__name__)

_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DIAGNOSTICS_LOG = _ROOT / "logs" / "touch_diagnostics.jsonl"
DEFAULT_FAILURE_THRESHOLD = 2

# Harmless system-level touch probe: top-right edge swipe down opens iOS Control
# Center (produces a clear visual overlay without tapping app controls), then
# upward swipe dismisses it back to the app.
SYSTEM_PROBE_SWIPE: Tuple[float, float, float, float] = (0.98, 0.02, 0.98, 0.42)
SYSTEM_PROBE_DISMISS_SWIPE: Tuple[float, float, float, float] = (0.5, 0.95, 0.5, 0.35)

MANUAL_BLUETOOTH_ACTION = "请人工关闭再打开设备蓝牙总开关（设置 → 蓝牙），待重新连接后重试"


class TouchStatus(str, Enum):
    OK = "ok"
    UNCHANGED = "unchanged"
    RECOVERED = "recovered"
    DEVICE_TOUCH_DEAD = "device_touch_dead"
    APP_TOUCH_DEAD = "app_touch_dead"
    PAGE_FROZEN = "page_frozen"
    STREAM_STALE = "stream_stale"
    HEAL_RETEST_FAILED = "heal_retest_failed"
    # Reserved for TASK-2 (screen precheck: lock screen / system popups)
    LOCKED = "locked"
    SYSTEM_POPUP = "system_popup"
    UPDATE_POPUP_DISMISSED = "update_popup_dismissed"


TOUCH_STATUS_VALUES = frozenset(s.value for s in TouchStatus)

ScreenGuardHook = Callable[..., Optional[Dict[str, Any]]]


def _parse_retest_point(raw: Any) -> Optional[Tuple[float, float]]:
    if raw is None:
        return None
    if isinstance(raw, (list, tuple)) and len(raw) >= 2:
        try:
            nx = max(0.0, min(1.0, float(raw[0])))
            ny = max(0.0, min(1.0, float(raw[1])))
            return (nx, ny)
        except (TypeError, ValueError):
            return None
    if isinstance(raw, dict):
        x = raw.get("nx") if raw.get("nx") is not None else raw.get("x")
        y = raw.get("ny") if raw.get("ny") is not None else raw.get("y")
        if x is not None and y is not None:
            try:
                nx = max(0.0, min(1.0, float(x)))
                ny = max(0.0, min(1.0, float(y)))
                return (nx, ny)
            except (TypeError, ValueError):
                return None
    return None


def _public_retest(retest: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if retest is None:
        return None
    return {k: v for k, v in retest.items() if k != "after_bytes"}


def _default_prefer_stream(udid: str) -> bool:
    dev = state.get_device(udid)
    if (not dev or not getattr(dev, "local_wda_port", None)) and esp32_hid_registry.is_configured(udid):
        return True
    return state.streams.get(udid) is not None


class TouchRecoveryService:
    """Tracks consecutive tap_check failures, diagnoses failure layers, executes
    post-heal real touch retests, runs the 3-step recovery ladder, and persists
    structured JSONL diagnostic records."""

    def __init__(
        self,
        *,
        log_path: Optional[Path | str] = None,
        failure_threshold: Optional[int] = None,
        screen_guard_hook: Optional[ScreenGuardHook] = None,
    ) -> None:
        self._lock = threading.Lock()
        self._log_lock = threading.Lock()
        self._streaks: Dict[str, int] = {}
        self._log_path: Optional[Path] = Path(log_path) if log_path is not None else None
        self._failure_threshold: Optional[int] = (
            max(1, int(failure_threshold)) if failure_threshold is not None else None
        )
        self._screen_guard_hook: Optional[ScreenGuardHook] = screen_guard_hook

    # ── configuration & precheck hook ────────────────────────────────
    @property
    def failure_threshold(self) -> int:
        if self._failure_threshold is not None:
            return self._failure_threshold
        raw = os.environ.get("IOS_TOUCH_FAIL_THRESHOLD")
        if raw:
            try:
                return max(1, int(raw))
            except ValueError:
                pass
        return DEFAULT_FAILURE_THRESHOLD

    def set_failure_threshold(self, threshold: Optional[int]) -> None:
        with self._lock:
            self._failure_threshold = max(1, int(threshold)) if threshold is not None else None

    @property
    def diagnostics_log_path(self) -> Path:
        if self._log_path is not None:
            return self._log_path
        env_path = os.environ.get("IOS_TOUCH_DIAG_LOG")
        if env_path:
            return Path(env_path)
        return DEFAULT_DIAGNOSTICS_LOG

    def set_diagnostics_log_path(self, path: Optional[Path | str]) -> None:
        with self._log_lock:
            self._log_path = Path(path) if path is not None else None

    def set_screen_guard_hook(self, hook: Optional[ScreenGuardHook]) -> None:
        with self._lock:
            self._screen_guard_hook = hook

    def register_screen_guard_hook(self, hook: Optional[ScreenGuardHook]) -> None:
        """Alias for ``set_screen_guard_hook`` used by TASK-2 screen guard integration."""
        self.set_screen_guard_hook(hook)

    def get_screen_guard_hook(self) -> Optional[ScreenGuardHook]:
        with self._lock:
            return self._screen_guard_hook

    def run_screen_guard(
        self,
        udid: str,
        raw_jpeg: Optional[bytes],
        **kwargs: Any,
    ) -> Optional[Dict[str, Any]]:
        """Invoke the registered TASK-2 precheck hook before any touch action.

        Returns ``None`` to allow touching, a normalized ``update_popup_dismissed``
        result when a pure update prompt was safely deferred, or a normalized
        blocking dict (``ok=False, blocked=True, changed=False, status=...``)
        to halt immediately.
        """
        hook = self.get_screen_guard_hook()
        if hook is None:
            return None
        try:
            res = hook(udid, raw_jpeg, **kwargs)
        except AppError:
            raise
        except Exception as exc:  # noqa: BLE001 — never crash caller on hook error
            _log.warning("screen_guard_hook failed for %s: %s", udid[:8], exc)
            return None
        if not res:
            return None
        status = str(res.get("status") or TouchStatus.SYSTEM_POPUP.value)
        if res.get("blocked") is False:
            if status == TouchStatus.UPDATE_POPUP_DISMISSED.value:
                return {
                    **res,
                    "ok": True,
                    "blocked": False,
                    "hard_stop": False,
                    "changed": bool(res.get("changed", True)),
                    "status": TouchStatus.UPDATE_POPUP_DISMISSED.value,
                }
            return None
        return {
            **res,
            "ok": False,
            "blocked": True,
            "hard_stop": bool(res.get("hard_stop", True)),
            "tap_executed": False,
            "changed": False,
            "status": status,
        }

    # ── consecutive failure tracking ─────────────────────────────────
    def record_tap_outcome(self, udid: str, *, changed: bool) -> int:
        with self._lock:
            if changed:
                self._streaks[udid] = 0
                return 0
            nxt = self._streaks.get(udid, 0) + 1
            self._streaks[udid] = nxt
            return nxt

    def reset_failure_streak(self, udid: str) -> None:
        with self._lock:
            self._streaks[udid] = 0

    def get_failure_streak(self, udid: str) -> int:
        with self._lock:
            return self._streaks.get(udid, 0)

    def clear_streaks(self) -> None:
        with self._lock:
            self._streaks.clear()

    # ── frame capture & freshness ────────────────────────────────────
    @staticmethod
    def _stream_frame_meta(udid: str, max_age: float = 5.0) -> Tuple[Optional[int], Optional[float], bool]:
        session = state.streams.get(udid)
        if session is None:
            return None, None, False
        info_fn = getattr(session, "latest_frame_info", None)
        if callable(info_fn):
            try:
                info = info_fn(max_age=max_age)
                if info is not None:
                    return int(info[1]), float(info[2]), True
                return None, None, True
            except Exception:  # noqa: BLE001
                return None, None, True
        seq = getattr(session, "frame_seq", None)
        ts = getattr(session, "_latest_ts", None)
        return (int(seq) if seq is not None else None), (float(ts) if ts is not None else None), True

    @classmethod
    def capture_frame(
        cls,
        udid: str,
        *,
        prefer_stream: Optional[bool] = None,
        max_age: float = 5.0,
    ) -> Dict[str, Any]:
        from services.ios_control_service import ios_control_service

        use_stream = _default_prefer_stream(udid) if prefer_stream is None else bool(prefer_stream)
        shot = ios_control_service.screenshot(udid, as_base64=False, prefer_stream=use_stream)
        raw = shot["bytes"]
        source = str(shot.get("source") or ("stream" if use_stream else "wda"))
        seq = shot.get("frame_seq")
        ts = shot.get("frame_ts")
        stream_present = state.streams.get(udid) is not None
        if source == "stream" and seq is None:
            s_seq, s_ts, stream_present = cls._stream_frame_meta(udid, max_age=max_age)
            seq = s_seq
            if ts is None:
                ts = s_ts
        return {
            "bytes": raw,
            "source": source,
            "frame_seq": seq,
            "frame_ts": ts,
            "stream_present": stream_present,
        }

    @classmethod
    def is_stream_stale(
        cls,
        udid: str,
        before: Dict[str, Any],
        after: Dict[str, Any],
        *,
        max_age: float = 5.0,
    ) -> Tuple[bool, Dict[str, Any]]:
        b_seq = before.get("frame_seq")
        a_seq = after.get("frame_seq")
        info: Dict[str, Any] = {
            "before_seq": b_seq,
            "after_seq": a_seq,
            "before_source": before.get("source"),
            "after_source": after.get("source"),
        }
        if after.get("source") == "stream" and before.get("source") == "stream":
            if b_seq is not None and a_seq is not None and a_seq == b_seq and before.get("bytes") == after.get("bytes"):
                info["reason"] = "frame_seq_unchanged"
                return True, info
            session = state.streams.get(udid)
            if session is not None and callable(getattr(session, "latest_frame_info", None)):
                try:
                    if session.latest_frame_info(max_age=max_age) is None:
                        info["reason"] = "stream_frame_expired"
                        return True, info
                except Exception:  # noqa: BLE001
                    pass
        return False, info

    # ── HID health inspection ────────────────────────────────────────
    @staticmethod
    def inspect_hid_health(udid: str) -> Dict[str, Any]:
        if not esp32_hid_registry.is_configured(udid):
            return {"configured": False, "healthy": True, "anomalies": [], "status": None}
        st = esp32_hid_registry.status(udid, refresh=True)
        anomalies: List[str] = []
        if not st.get("online"):
            anomalies.append("hid_offline")
        if not st.get("ble_connected"):
            anomalies.append("ble_disconnected")
        if st.get("ble_connected") and st.get("ble_encrypted") is False:
            anomalies.append("ble_unencrypted")
        if st.get("sub_touch") == 0:
            anomalies.append("sub_touch_unsubscribed")
        if st.get("touch_active"):
            anomalies.append("touch_active_stuck")
        return {
            "configured": True,
            "healthy": len(anomalies) == 0,
            "anomalies": anomalies,
            "status": {
                "online": st.get("online"),
                "ble_connected": st.get("ble_connected"),
                "ble_encrypted": st.get("ble_encrypted"),
                "sub_touch": st.get("sub_touch"),
                "sub_kbd": st.get("sub_kbd"),
                "sub_consumer": st.get("sub_consumer"),
                "touch_active": st.get("touch_active"),
                "tx_count": st.get("tx_count"),
                "last_notify_status": st.get("last_notify_status"),
                "ble_reconnects": st.get("ble_reconnects"),
                "error": st.get("error"),
            },
        }

    # ── real touch retest (post-heal / system probe / in-app) ────────
    def run_touch_retest(
        self,
        udid: str,
        *,
        retest_point: Any = None,
        probe_mode: str = "system",
        prefer_stream: Optional[bool] = None,
        wait_s: float = 0.45,
        threshold: float = 0.6,
        pixel_pct_threshold: float = 1.2,
        local_pct_threshold: float = 3.0,
        stage: str = "touch_retest",
    ) -> Dict[str, Any]:
        from services.ios_control_service import ios_control_service

        pt = _parse_retest_point(retest_point)
        use_stream = _default_prefer_stream(udid) if prefer_stream is None else bool(prefer_stream)

        try:
            before = self.capture_frame(udid, prefer_stream=use_stream)
        except Exception as exc:  # noqa: BLE001
            return {
                "ok": False,
                "changed": False,
                "stale": False,
                "status": TouchStatus.HEAL_RETEST_FAILED.value,
                "probe": "tap_point" if pt else "system_control_center",
                "reason": "before_screenshot_failed",
                "error": str(exc),
            }

        guard = self.run_screen_guard(
            udid,
            before["bytes"],
            stage=stage,
            source=str(before.get("source") or "unknown"),
            prefer_stream=use_stream,
            allow_dismiss_update_popup=False,
        )
        if guard is not None:
            return guard

        tap_xy: Optional[Tuple[float, float]] = None
        if pt is not None and probe_mode != "system":
            tap_xy = pt
            probe_used = "tap_point"
            try:
                ios_control_service.tap(udid, {"nx": pt[0], "ny": pt[1]})
            except Exception as exc:  # noqa: BLE001
                return {
                    "ok": False,
                    "changed": False,
                    "stale": False,
                    "status": TouchStatus.HEAL_RETEST_FAILED.value,
                    "probe": probe_used,
                    "tap": [round(pt[0], 4), round(pt[1], 4)],
                    "reason": "touch_send_failed",
                    "error": str(exc),
                }
        elif pt is not None and probe_mode == "system" and stage == "heal_retest":
            # Explicit retest_point supplied to hid_heal overrides default system probe
            tap_xy = pt
            probe_used = "tap_point"
            try:
                ios_control_service.tap(udid, {"nx": pt[0], "ny": pt[1]})
            except Exception as exc:  # noqa: BLE001
                return {
                    "ok": False,
                    "changed": False,
                    "stale": False,
                    "status": TouchStatus.HEAL_RETEST_FAILED.value,
                    "probe": probe_used,
                    "tap": [round(pt[0], 4), round(pt[1], 4)],
                    "reason": "touch_send_failed",
                    "error": str(exc),
                }
        else:
            probe_used = "system_control_center"
            x1, y1, x2, y2 = SYSTEM_PROBE_SWIPE
            try:
                ios_control_service.swipe(
                    udid,
                    {"nx1": x1, "ny1": y1, "nx2": x2, "ny2": y2, "duration": 0.35, "hold_end": 0.15},
                )
            except Exception as exc:  # noqa: BLE001
                return {
                    "ok": False,
                    "changed": False,
                    "stale": False,
                    "status": TouchStatus.HEAL_RETEST_FAILED.value,
                    "probe": probe_used,
                    "reason": "probe_send_failed",
                    "error": str(exc),
                }

        if wait_s > 0:
            time.sleep(wait_s)

        try:
            after = self.capture_frame(udid, prefer_stream=use_stream)
        except Exception as exc:  # noqa: BLE001
            return {
                "ok": False,
                "changed": False,
                "stale": False,
                "status": TouchStatus.HEAL_RETEST_FAILED.value,
                "probe": probe_used,
                "reason": "after_screenshot_failed",
                "error": str(exc),
            }

        stale, stale_info = self.is_stream_stale(udid, before, after)
        metrics = image_diff_metrics(
            before["bytes"],
            after["bytes"],
            tap_xy=tap_xy,
            threshold=threshold,
            pixel_pct_threshold=pixel_pct_threshold,
            local_pct_threshold=local_pct_threshold,
        )

        # Restore screen cleanly if the system Control Center probe opened an overlay.
        dismissed = False
        if probe_used == "system_control_center" and metrics["changed"] and not stale:
            dx1, dy1, dx2, dy2 = SYSTEM_PROBE_DISMISS_SWIPE
            with suppress(Exception):
                ios_control_service.swipe(
                    udid,
                    {"nx1": dx1, "ny1": dy1, "nx2": dx2, "ny2": dy2, "duration": 0.25},
                )
                if wait_s > 0:
                    time.sleep(min(0.25, wait_s))
                dismissed = True

        if stale:
            status = TouchStatus.STREAM_STALE.value
            effective_changed = False
        elif metrics["changed"]:
            status = TouchStatus.OK.value
            effective_changed = True
        else:
            status = TouchStatus.HEAL_RETEST_FAILED.value
            effective_changed = False

        return {
            "ok": effective_changed,
            "changed": effective_changed,
            "stale": stale,
            "status": status,
            "probe": probe_used,
            "tap": [round(tap_xy[0], 4), round(tap_xy[1], 4)] if tap_xy else None,
            "source": after.get("source") or before.get("source") or "wda",
            "diff_score": metrics["diff_score"],
            "changed_pct": metrics["changed_pct"],
            "local_changed_pct": metrics["local_changed_pct"],
            "frame_seq_before": before.get("frame_seq"),
            "frame_seq_after": after.get("frame_seq"),
            "dismissed": dismissed if probe_used == "system_control_center" else None,
            "stale_info": stale_info if stale else None,
            "after_bytes": after.get("bytes"),
        }

    # ── layered diagnosis ────────────────────────────────────────────
    def diagnose_failure(
        self,
        udid: str,
        *,
        caller_app: Optional[str] = None,
        prefer_stream: Optional[bool] = None,
        wait_s: float = 0.45,
        stream_already_stale: bool = False,
        stream_stale_info: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        from services.ios_control_service import ios_control_service

        fg = ios_control_service.get_foreground_app(udid, caller_app=caller_app)
        hid_info = self.inspect_hid_health(udid)

        if stream_already_stale:
            return {
                "status": TouchStatus.STREAM_STALE.value,
                "layer": "stream",
                "foreground": fg,
                "hid": hid_info,
                "system_probe": None,
                "evidence": {
                    "stream_stale": True,
                    "stale_info": stream_stale_info,
                    "hid_anomalies": hid_info["anomalies"],
                },
                "blocked": False,
            }

        # Check stream freshness proactively when a stream session exists
        session = state.streams.get(udid)
        if session is not None and callable(getattr(session, "latest_frame_info", None)):
            try:
                if session.latest_frame_info(max_age=5.0) is None:
                    return {
                        "status": TouchStatus.STREAM_STALE.value,
                        "layer": "stream",
                        "foreground": fg,
                        "hid": hid_info,
                        "system_probe": None,
                        "evidence": {
                            "stream_stale": True,
                            "stale_info": {"reason": "stream_frame_expired"},
                            "hid_anomalies": hid_info["anomalies"],
                        },
                        "blocked": False,
                    }
            except Exception:  # noqa: BLE001
                pass

        # If HID hardware channel is explicitly down / unsubscribed, classify device layer
        hard_hid_faults = {"hid_offline", "ble_disconnected", "sub_touch_unsubscribed"}
        if hid_info["configured"] and (set(hid_info["anomalies"]) & hard_hid_faults):
            return {
                "status": TouchStatus.DEVICE_TOUCH_DEAD.value,
                "layer": "device",
                "foreground": fg,
                "hid": hid_info,
                "system_probe": {"skipped": True, "reason": "hid_channel_unhealthy", "changed": False},
                "evidence": {
                    "stream_stale": False,
                    "hid_anomalies": hid_info["anomalies"],
                    "system_probe_changed": False,
                },
                "blocked": False,
            }

        # Execute harmless system-level touch probe to separate device-wide vs app-level failure
        sys_probe = self.run_touch_retest(
            udid,
            retest_point=None,
            probe_mode="system",
            prefer_stream=prefer_stream,
            wait_s=wait_s,
            stage="layered_diagnosis_system_probe",
        )
        if sys_probe.get("blocked"):
            return {
                "status": sys_probe["status"],
                "layer": "guard",
                "foreground": fg,
                "hid": hid_info,
                "system_probe": None,
                "evidence": {"blocked_by_guard": True},
                "blocked": True,
                "guard": sys_probe,
            }

        pub_probe = _public_retest(sys_probe)
        if sys_probe.get("stale") or sys_probe.get("status") == TouchStatus.STREAM_STALE.value:
            return {
                "status": TouchStatus.STREAM_STALE.value,
                "layer": "stream",
                "foreground": fg,
                "hid": hid_info,
                "system_probe": pub_probe,
                "evidence": {
                    "stream_stale": True,
                    "stale_info": sys_probe.get("stale_info"),
                    "hid_anomalies": hid_info["anomalies"],
                },
                "blocked": False,
            }

        if not sys_probe.get("changed"):
            return {
                "status": TouchStatus.DEVICE_TOUCH_DEAD.value,
                "layer": "device",
                "foreground": fg,
                "hid": hid_info,
                "system_probe": pub_probe,
                "evidence": {
                    "stream_stale": False,
                    "hid_anomalies": hid_info["anomalies"],
                    "system_probe_changed": False,
                },
                "blocked": False,
            }

        return {
            "status": TouchStatus.APP_TOUCH_DEAD.value,
            "layer": "app",
            "foreground": fg,
            "hid": hid_info,
            "system_probe": pub_probe,
            "evidence": {
                "stream_stale": False,
                "hid_anomalies": hid_info["anomalies"],
                "system_probe_changed": True,
            },
            "blocked": False,
        }

    # ── 3-step auto-recovery ladder ──────────────────────────────────
    def recover(
        self,
        udid: str,
        *,
        retest_point: Any = None,
        caller_app: Optional[str] = None,
        app_name: Optional[str] = None,
        prefer_stream: Optional[bool] = None,
        wait_s: float = 0.45,
        settle_s: float = 0.8,
        trigger_metrics: Optional[Dict[str, Any]] = None,
        initial_diagnosis: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Execute layered diagnosis followed by the 3-step automatic recovery ladder:
          Step 1: hid_heal + real touch retest (+ in-app retest for app-layer failure)
          Step 2: Home (combo cmd+h / home key) + verify home change + re-open App + retest
          Step 3: restart_app (Zero-WDA go-ios kill/launch without 409) + retest
          Fallback: escalate to human with Bluetooth toggle instructions only if all 3 fail.
        """
        from services.ios_control_service import ios_control_service

        pt = _parse_retest_point(retest_point)
        use_stream = _default_prefer_stream(udid) if prefer_stream is None else bool(prefer_stream)

        diagnosis = initial_diagnosis or self.diagnose_failure(
            udid,
            caller_app=caller_app,
            prefer_stream=use_stream,
            wait_s=wait_s,
        )
        if diagnosis.get("blocked"):
            return diagnosis["guard"]

        fg = diagnosis["foreground"]
        bundle_id = str(fg.get("bundle_id") or "").strip()

        if diagnosis["status"] == TouchStatus.STREAM_STALE.value:
            self.write_diagnostic_log(
                udid=udid,
                app=fg,
                diagnosis_status=TouchStatus.STREAM_STALE.value,
                heal_before_retest={"trigger": trigger_metrics, "system_probe": diagnosis.get("system_probe")},
                heal_after_retest=None,
                ladder_steps=[],
                recovered_at_step=None,
                final_status=TouchStatus.STREAM_STALE.value,
                needs_human=False,
                manual_action=None,
            )
            return {
                "ok": False,
                "changed": False,
                "status": TouchStatus.STREAM_STALE.value,
                "recovered_at_step": None,
                "failed_at_step": None,
                "needs_human": False,
                "manual_action": None,
                "foreground": fg,
                "diagnosis": diagnosis,
                "ladder_steps": [],
            }

        heal_before_retest: Dict[str, Any] = {
            "trigger": trigger_metrics,
            "system_probe": diagnosis.get("system_probe"),
            "hid_anomalies": diagnosis.get("hid", {}).get("anomalies", []),
        }
        heal_after_retest: Optional[Dict[str, Any]] = None
        ladder_steps: List[Dict[str, Any]] = []
        last_after_bytes: Optional[bytes] = None
        is_app_layer = diagnosis["status"] in (
            TouchStatus.APP_TOUCH_DEAD.value,
            TouchStatus.PAGE_FROZEN.value,
        )

        # ── Step 1: hid_heal + real touch retest ─────────────────────
        if esp32_hid_registry.is_configured(udid):
            try:
                heal_res = ios_control_service.hid_heal(
                    udid,
                    full=True,
                    refresh_zoom=True,
                    verify_touch=True,
                    probe_mode="system",
                    wait_s=wait_s,
                    caller_app=bundle_id or caller_app,
                    _from_ladder=True,
                )
            except Exception as exc:  # noqa: BLE001
                heal_res = {
                    "ok": False,
                    "hid_ok": False,
                    "ble_ok": False,
                    "touch_verified": False,
                    "status": TouchStatus.HEAL_RETEST_FAILED.value,
                    "error": str(exc),
                    "retest": None,
                }

            if heal_res.get("blocked"):
                return heal_res

            if heal_res.get("status") == TouchStatus.STREAM_STALE.value:
                self.write_diagnostic_log(
                    udid=udid,
                    app=fg,
                    diagnosis_status=TouchStatus.STREAM_STALE.value,
                    heal_before_retest=heal_before_retest,
                    heal_after_retest=heal_res.get("retest"),
                    ladder_steps=[{"step": 1, "action": "hid_heal", "ok": False, "status": TouchStatus.STREAM_STALE.value}],
                    recovered_at_step=None,
                    final_status=TouchStatus.STREAM_STALE.value,
                    needs_human=False,
                    manual_action=None,
                )
                return {
                    "ok": False,
                    "changed": False,
                    "status": TouchStatus.STREAM_STALE.value,
                    "recovered_at_step": None,
                    "failed_at_step": 1,
                    "needs_human": False,
                    "manual_action": None,
                    "foreground": fg,
                    "diagnosis": diagnosis,
                    "ladder_steps": [{"step": 1, "action": "hid_heal", "ok": False, "status": TouchStatus.STREAM_STALE.value}],
                }

            heal_after_retest = {
                "hid_ok": heal_res.get("hid_ok"),
                "ble_ok": heal_res.get("ble_ok"),
                "touch_verified": heal_res.get("touch_verified"),
                "status": heal_res.get("status"),
                "system_retest": _public_retest(heal_res.get("retest")),
            }
            step1_ok = bool(heal_res.get("ok") and heal_res.get("touch_verified"))

            # For app-layer failures, system touch may already work while the app
            # still ignores taps; verify in-app touch before declaring Step 1 fixed.
            if step1_ok and is_app_layer and pt is not None:
                app_retest = self.run_touch_retest(
                    udid,
                    retest_point=pt,
                    probe_mode="tap",
                    prefer_stream=use_stream,
                    wait_s=wait_s,
                    stage="step1_app_retest",
                )
                if app_retest.get("blocked"):
                    return app_retest
                if app_retest.get("after_bytes"):
                    last_after_bytes = app_retest["after_bytes"]
                heal_after_retest["app_retest"] = _public_retest(app_retest)
                step1_ok = bool(app_retest.get("changed"))

            ladder_steps.append({
                "step": 1,
                "action": "hid_heal",
                "ok": step1_ok,
                "hid_ok": heal_res.get("hid_ok"),
                "ble_ok": heal_res.get("ble_ok"),
                "touch_verified": heal_res.get("touch_verified"),
                "status": TouchStatus.RECOVERED.value if step1_ok else str(heal_res.get("status") or TouchStatus.HEAL_RETEST_FAILED.value),
                "retest": heal_after_retest,
            })

            if step1_ok:
                self.reset_failure_streak(udid)
                self.write_diagnostic_log(
                    udid=udid,
                    app=fg,
                    diagnosis_status=diagnosis["status"],
                    heal_before_retest=heal_before_retest,
                    heal_after_retest=heal_after_retest,
                    ladder_steps=ladder_steps,
                    recovered_at_step=1,
                    final_status=TouchStatus.RECOVERED.value,
                    needs_human=False,
                    manual_action=None,
                )
                return {
                    "ok": True,
                    "changed": True,
                    "status": TouchStatus.RECOVERED.value,
                    "recovered_at_step": 1,
                    "failed_at_step": None,
                    "needs_human": False,
                    "manual_action": None,
                    "foreground": fg,
                    "diagnosis": diagnosis,
                    "heal_before_retest": heal_before_retest,
                    "heal_after_retest": heal_after_retest,
                    "ladder_steps": ladder_steps,
                    "after_bytes": last_after_bytes,
                }
        else:
            ladder_steps.append({
                "step": 1,
                "action": "hid_heal",
                "ok": False,
                "skipped": True,
                "reason": "hid_not_configured",
            })

        # ── Step 2: Home (combo cmd+h / home key) -> re-open App -> retest ──
        home_changed = False
        home_diff_score: Optional[float] = None
        home_method = "unknown"
        home_error: Optional[str] = None
        try:
            before_home = self.capture_frame(udid, prefer_stream=use_stream)
            guard = self.run_screen_guard(
                udid,
                before_home["bytes"],
                stage="step2_home",
                source=str(before_home.get("source") or "unknown"),
                prefer_stream=use_stream,
                allow_dismiss_update_popup=False,
            )
            if guard is not None:
                return guard

            if esp32_hid_registry.should_use_hid(udid):
                try:
                    ios_control_service.hid_combo(udid, ["cmd"], "h", hold_ms=40)
                    home_method = "hid_combo_cmd_h"
                except Exception:  # noqa: BLE001
                    ios_control_service.key(udid, "home")
                    home_method = "hid_key_home"
            else:
                try:
                    ios_control_service.button(udid, "home")
                    home_method = "button_home"
                except Exception:  # noqa: BLE001
                    ios_control_service.key(udid, "home")
                    home_method = "key_home"

            if wait_s > 0:
                time.sleep(wait_s)
            after_home = self.capture_frame(udid, prefer_stream=use_stream)
            home_metrics = image_diff_metrics(before_home["bytes"], after_home["bytes"])
            home_changed = bool(home_metrics["changed"])
            home_diff_score = float(home_metrics["diff_score"])
            last_after_bytes = after_home.get("bytes")
        except Exception as exc:  # noqa: BLE001
            home_error = str(exc)

        if not bundle_id:
            ladder_steps.append({
                "step": 2,
                "action": "home_reenter_app",
                "ok": False,
                "skipped": True,
                "reason": "unknown_app",
                "home_method": home_method,
                "home_changed": home_changed,
                "home_diff_score": home_diff_score,
                "error": home_error,
            })
        else:
            reopen_res: Optional[Dict[str, Any]] = None
            reopen_error: Optional[str] = None
            try:
                reopen_res = ios_control_service.launch_app(udid, bundle_id, app_name=app_name)
            except Exception as exc:  # noqa: BLE001
                reopen_error = str(exc)

            step2_retest: Optional[Dict[str, Any]] = None
            step2_ok = False
            if reopen_error is None:
                if settle_s > 0:
                    time.sleep(settle_s)
                step2_retest = self.run_touch_retest(
                    udid,
                    retest_point=pt,
                    probe_mode="tap" if pt is not None else "system",
                    prefer_stream=use_stream,
                    wait_s=wait_s,
                    stage="step2_retest",
                )
                if step2_retest.get("blocked"):
                    return step2_retest
                if step2_retest.get("after_bytes"):
                    last_after_bytes = step2_retest["after_bytes"]
                step2_ok = bool(step2_retest.get("changed"))

            ladder_steps.append({
                "step": 2,
                "action": "home_reenter_app",
                "ok": step2_ok,
                "home_method": home_method,
                "home_changed": home_changed,
                "home_diff_score": home_diff_score,
                "home_error": home_error,
                "reopen": reopen_res,
                "reopen_error": reopen_error,
                "retest": _public_retest(step2_retest),
            })

            if step2_ok:
                self.reset_failure_streak(udid)
                self.write_diagnostic_log(
                    udid=udid,
                    app=fg,
                    diagnosis_status=diagnosis["status"],
                    heal_before_retest=heal_before_retest,
                    heal_after_retest=heal_after_retest,
                    ladder_steps=ladder_steps,
                    recovered_at_step=2,
                    final_status=TouchStatus.RECOVERED.value,
                    needs_human=False,
                    manual_action=None,
                )
                return {
                    "ok": True,
                    "changed": True,
                    "status": TouchStatus.RECOVERED.value,
                    "recovered_at_step": 2,
                    "failed_at_step": None,
                    "needs_human": False,
                    "manual_action": None,
                    "foreground": fg,
                    "diagnosis": diagnosis,
                    "heal_before_retest": heal_before_retest,
                    "heal_after_retest": heal_after_retest,
                    "ladder_steps": ladder_steps,
                    "after_bytes": last_after_bytes,
                }

        # ── Step 3: restart_app (Zero-WDA go-ios kill/launch) -> retest ──
        step3_ran = False
        if not bundle_id:
            ladder_steps.append({
                "step": 3,
                "action": "restart_app",
                "ok": False,
                "skipped": True,
                "reason": "unknown_app",
            })
        else:
            step3_ran = True
            with suppress(Exception):
                pre_step3 = self.capture_frame(udid, prefer_stream=use_stream)
                guard = self.run_screen_guard(
                    udid,
                    pre_step3["bytes"],
                    stage="step3_restart",
                    source=str(pre_step3.get("source") or "unknown"),
                    prefer_stream=use_stream,
                    allow_dismiss_update_popup=False,
                )
                if guard is not None:
                    return guard

            restart_res: Optional[Dict[str, Any]] = None
            restart_error: Optional[str] = None
            try:
                restart_res = ios_control_service.restart_app(udid, bundle_id, app_name=app_name)
            except Exception as exc:  # noqa: BLE001
                restart_error = str(exc)

            step3_retest: Optional[Dict[str, Any]] = None
            step3_ok = False
            if restart_error is None:
                if settle_s > 0:
                    time.sleep(settle_s)
                step3_retest = self.run_touch_retest(
                    udid,
                    retest_point=pt,
                    probe_mode="tap" if pt is not None else "system",
                    prefer_stream=use_stream,
                    wait_s=wait_s,
                    stage="step3_retest",
                )
                if step3_retest.get("blocked"):
                    return step3_retest
                if step3_retest.get("after_bytes"):
                    last_after_bytes = step3_retest["after_bytes"]
                step3_ok = bool(step3_retest.get("changed"))

            ladder_steps.append({
                "step": 3,
                "action": "restart_app",
                "ok": step3_ok,
                "restart": restart_res,
                "restart_error": restart_error,
                "retest": _public_retest(step3_retest),
            })

            if step3_ok:
                self.reset_failure_streak(udid)
                self.write_diagnostic_log(
                    udid=udid,
                    app=fg,
                    diagnosis_status=diagnosis["status"],
                    heal_before_retest=heal_before_retest,
                    heal_after_retest=heal_after_retest,
                    ladder_steps=ladder_steps,
                    recovered_at_step=3,
                    final_status=TouchStatus.RECOVERED.value,
                    needs_human=False,
                    manual_action=None,
                )
                return {
                    "ok": True,
                    "changed": True,
                    "status": TouchStatus.RECOVERED.value,
                    "recovered_at_step": 3,
                    "failed_at_step": None,
                    "needs_human": False,
                    "manual_action": None,
                    "foreground": fg,
                    "diagnosis": diagnosis,
                    "heal_before_retest": heal_before_retest,
                    "heal_after_retest": heal_after_retest,
                    "ladder_steps": ladder_steps,
                    "after_bytes": last_after_bytes,
                }

        # ── All 3 steps failed -> refine layer & escalate to human ───
        final_diag_status = diagnosis["status"]
        if (
            final_diag_status == TouchStatus.APP_TOUCH_DEAD.value
            and step3_ran
            and (diagnosis.get("evidence", {}).get("system_probe_changed") or home_changed)
        ):
            final_diag_status = TouchStatus.PAGE_FROZEN.value
            diagnosis["status"] = final_diag_status
            diagnosis["layer"] = "page"
            diagnosis.setdefault("evidence", {})["app_restart_still_unresponsive"] = True
            diagnosis["evidence"]["home_changed"] = home_changed

        self.write_diagnostic_log(
            udid=udid,
            app=fg,
            diagnosis_status=final_diag_status,
            heal_before_retest=heal_before_retest,
            heal_after_retest=heal_after_retest,
            ladder_steps=ladder_steps,
            recovered_at_step=None,
            final_status=final_diag_status,
            needs_human=True,
            manual_action=MANUAL_BLUETOOTH_ACTION,
        )
        return {
            "ok": False,
            "changed": False,
            "status": final_diag_status,
            "recovered_at_step": None,
            "failed_at_step": 3,
            "needs_human": True,
            "manual_action": MANUAL_BLUETOOTH_ACTION,
            "foreground": fg,
            "diagnosis": diagnosis,
            "heal_before_retest": heal_before_retest,
            "heal_after_retest": heal_after_retest,
            "ladder_steps": ladder_steps,
            "after_bytes": last_after_bytes,
        }

    # ── structured JSONL diagnostics log ─────────────────────────────
    def write_diagnostic_log(
        self,
        *,
        udid: str,
        app: Dict[str, Any],
        diagnosis_status: str,
        heal_before_retest: Optional[Dict[str, Any]],
        heal_after_retest: Optional[Dict[str, Any]],
        ladder_steps: List[Dict[str, Any]],
        recovered_at_step: Optional[int],
        final_status: str,
        needs_human: bool,
        manual_action: Optional[str],
    ) -> Dict[str, Any]:
        record: Dict[str, Any] = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "udid": udid,
            "app": {
                "bundle_id": str((app or {}).get("bundle_id") or ""),
                "source": str((app or {}).get("source") or "unknown"),
            },
            "diagnosis_status": str(diagnosis_status),
            "heal_before_retest": heal_before_retest,
            "heal_after_retest": heal_after_retest,
            "ladder_steps": ladder_steps,
            "recovered_at_step": recovered_at_step,
            "final_status": str(final_status),
            "needs_human": bool(needs_human),
            "manual_action": manual_action,
        }
        line = json.dumps(record, ensure_ascii=False, default=str)
        log_path = self.diagnostics_log_path
        with self._log_lock:
            try:
                log_path.parent.mkdir(parents=True, exist_ok=True)
                with open(log_path, "a", encoding="utf-8") as fh:
                    fh.write(line + "\n")
            except OSError as exc:
                _log.warning("failed to write touch diagnostic log %s: %s", log_path, exc)

        summary = (
            f"touch_diag udid={udid[:8]} app={record['app']['bundle_id'] or 'unknown'}"
            f"({record['app']['source']}) diag={diagnosis_status} final={final_status}"
            f" recovered_at_step={recovered_at_step} needs_human={needs_human}"
        )
        if needs_human or final_status not in (TouchStatus.OK.value, TouchStatus.RECOVERED.value):
            _log.warning("%s", summary)
        else:
            _log.info("%s", summary)
        return record

    def read_diagnostics(
        self,
        udid: Optional[str] = None,
        *,
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        limit = max(1, min(500, int(limit or 50)))
        log_path = self.diagnostics_log_path
        with self._log_lock:
            if not log_path.exists():
                return []
            try:
                lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                return []

        records: List[Dict[str, Any]] = []
        for raw in lines:
            raw = raw.strip()
            if not raw:
                continue
            try:
                item = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(item, dict):
                continue
            if udid and item.get("udid") != udid:
                continue
            records.append(item)
        return records[-limit:]


touch_recovery_service = TouchRecoveryService()


def register_screen_guard_hook(hook: Optional[ScreenGuardHook]) -> None:
    """Register the TASK-2 screen guard precheck hook on the global recovery service."""
    touch_recovery_service.register_screen_guard_hook(hook)
