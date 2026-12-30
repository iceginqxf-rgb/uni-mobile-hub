"""Acceptance & unit tests for TASK-2: pre-tap lock-screen detection, system
popup hard-stop, pure update safe-defer policy, cross-platform OCR degradation,
and seamless integration with TASK-1 touch_recovery & all Agent API touch routes."""

from __future__ import annotations

import io
import json
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest.mock import MagicMock, patch

import pytest
from flask import Flask
from PIL import Image, ImageDraw

from api.agent_api import bp as agent_bp
from ios.esp32_hid import esp32_hid_registry
from services import ocr_service
from services.device_models import MobileDevice
from services.screen_guard import (
    LOCK_SCREEN_MESSAGE,
    analyze_popup_visual_style,
    classify_lock_screen,
    classify_system_popup,
    guard_before_touch,
    install_touch_recovery_guard,
    pick_safe_defer_button,
    precheck_frame,
    screen_guard,
    touch_recovery_guard_hook,
)
from services.runtime_state import state
from services.touch_recovery import TouchStatus, register_screen_guard_hook, touch_recovery_service
from utils.app_errors import AppError, ErrorCode


# ── Synthetic frame & OCR fixture builders ───────────────────────────────────
def _make_jpeg(size=(390, 844), bg=(235, 238, 245)) -> bytes:
    img = Image.new("RGB", size, bg)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=88)
    return buf.getvalue()


def _make_modal_popup_jpeg(size=(390, 844), backdrop=(35, 35, 42), card=(246, 246, 250)) -> bytes:
    """Synthetic iOS modal alert frame: dimmed periphery + bright centered card."""
    img = Image.new("RGB", size, backdrop)
    draw = ImageDraw.Draw(img)
    w, h = size
    draw.rounded_rectangle(
        (int(w * 0.14), int(h * 0.34), int(w * 0.86), int(h * 0.66)),
        radius=20,
        fill=card,
    )
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=90)
    return buf.getvalue()


def _item(
    text: str,
    *,
    cx: float = 0.5,
    cy: float = 0.5,
    w: float = 0.3,
    h: float = 0.04,
    confidence: float = 0.96,
) -> Dict[str, Any]:
    return {
        "text": text,
        "confidence": confidence,
        "x": round(max(0.0, cx - w / 2.0), 4),
        "y": round(max(0.0, cy - h / 2.0), 4),
        "w": round(w, 4),
        "h": round(h, 4),
        "cx": round(cx, 4),
        "cy": round(cy, 4),
    }


def _ocr_payload(items: List[Dict[str, Any]]) -> Dict[str, Any]:
    return {
        "items": items,
        "full_text": "\n".join(i["text"] for i in items),
        "count": len(items),
        "engine": "mock_vision",
        "level": "fast",
        "elapsed_ms": 12,
    }


def _passcode_keypad_items() -> List[Dict[str, Any]]:
    layout = [
        ("1", 0.25, 0.45), ("2", 0.50, 0.45), ("3", 0.75, 0.45),
        ("4", 0.25, 0.56), ("5", 0.50, 0.56), ("6", 0.75, 0.56),
        ("7", 0.25, 0.67), ("8", 0.50, 0.67), ("9", 0.75, 0.67),
        ("0", 0.50, 0.78),
    ]
    return [_item(d, cx=cx, cy=cy, w=0.12, h=0.06) for d, cx, cy in layout]


class _FakeAdapter:
    platform = "ios"

    def __init__(self, controllers: dict):
        self._controllers = controllers

    def discover(self):
        return list(state.devices.values())

    def adapter_for(self, udid: str):
        return self

    def controller(self, udid: str):
        return self._controllers[udid]

    def connect(self, udid: str):
        dev = state.get_device(udid)
        if dev:
            dev.connected = True
        return dev

    def is_zero_wda(self, udid: str) -> bool:
        return True


class _FakeStream:
    def __init__(self, frame: bytes, seq: int = 1):
        self._frame = frame
        self.frame_seq = seq
        self._latest_ts = 100.0

    def latest_frame_info(self, max_age: float = 5.0):
        return (self._frame, self.frame_seq, self._latest_ts)

    def latest_jpeg(self, max_age: float = 5.0):
        return self._frame


@pytest.fixture(autouse=True)
def _isolate_guard_and_recovery(tmp_path, monkeypatch):
    """Isolate screen_guard OCR/artifacts & touch_recovery hook/streaks per test."""
    prev_ocr = screen_guard.get_ocr_fn()
    prev_dir = screen_guard.get_artifact_dir()
    prev_hook = touch_recovery_service.get_screen_guard_hook()
    prev_log = touch_recovery_service._log_path
    prev_thresh = touch_recovery_service._failure_threshold

    monkeypatch.delenv("AGENT_PRECHECK_FAIL_CLOSED", raising=False)
    monkeypatch.delenv("AGENT_ALLOW_DISMISS_UPDATE_POPUP", raising=False)
    monkeypatch.delenv("AGENT_GUARD_LOG_DIR", raising=False)

    screen_guard.set_ocr_fn(None)
    screen_guard.set_artifact_dir(tmp_path / "guard")
    touch_recovery_service.clear_streaks()
    touch_recovery_service.set_diagnostics_log_path(tmp_path / "touch_diag.jsonl")
    touch_recovery_service.set_failure_threshold(2)
    install_touch_recovery_guard()

    yield tmp_path / "guard"

    screen_guard.set_ocr_fn(prev_ocr)
    screen_guard.set_artifact_dir(prev_dir)
    touch_recovery_service.set_screen_guard_hook(prev_hook)
    touch_recovery_service.set_diagnostics_log_path(prev_log)
    touch_recovery_service.set_failure_threshold(prev_thresh)
    touch_recovery_service.clear_streaks()


# ── 1. Lock screen detection (CN / EN / Traditional / Passcode) ──────────────
def test_lock_screen_cn_en_and_passcode_hard_stop_without_tap(_isolate_guard_and_recovery):
    frame = _make_jpeg(bg=(18, 22, 34))
    tap_mock = MagicMock()

    scenarios = [
        (
            "cn_lock",
            [
                _item("12月30日 星期三", cx=0.5, cy=0.14, w=0.45, h=0.03),
                _item("09:41", cx=0.5, cy=0.22, w=0.35, h=0.09),
                _item("向上轻扫以解锁", cx=0.5, cy=0.92, w=0.40, h=0.03),
            ],
        ),
        (
            "en_lock",
            [
                _item("Wednesday, December 30", cx=0.5, cy=0.14, w=0.55, h=0.03),
                _item("09:41", cx=0.5, cy=0.22, w=0.35, h=0.09),
                _item("Swipe up to open", cx=0.5, cy=0.92, w=0.42, h=0.03),
            ],
        ),
        (
            "clock_plus_date_only",
            [
                _item("12月30日 星期三", cx=0.5, cy=0.13, w=0.45, h=0.03),
                _item("15:30", cx=0.5, cy=0.22, w=0.35, h=0.085),
            ],
        ),
        (
            "passcode_cn",
            [
                _item("输入锁屏密码", cx=0.5, cy=0.24, w=0.40, h=0.04),
                *_passcode_keypad_items(),
                _item("紧急呼叫", cx=0.22, cy=0.90, w=0.20, h=0.03),
                _item("取消", cx=0.78, cy=0.90, w=0.15, h=0.03),
            ],
        ),
        (
            "passcode_keypad_plus_cancel",
            [
                *_passcode_keypad_items(),
                _item("取消", cx=0.78, cy=0.90, w=0.15, h=0.03),
            ],
        ),
        (
            "en_passcode",
            [
                _item("Enter Passcode", cx=0.5, cy=0.24, w=0.40, h=0.04),
                *_passcode_keypad_items(),
                _item("Emergency", cx=0.22, cy=0.90, w=0.22, h=0.03),
            ],
        ),
    ]

    for name, items in scenarios:
        res = guard_before_touch(
            f"ios-{name}",
            frame,
            tap_fn=tap_mock,
            ocr_fn=lambda _b, _items=items, **_kw: _ocr_payload(_items),
            artifact_dir=_isolate_guard_and_recovery,
        )
        assert res["ok"] is False, name
        assert res["status"] == TouchStatus.LOCKED.value, name
        assert res["locked"] is True, name
        assert res["blocked"] is True, name
        assert res["hard_stop"] is True, name
        assert res["tap_executed"] is False, name
        assert res["changed"] is False, name
        assert res["message"] == LOCK_SCREEN_MESSAGE, name
        assert res["signals"], name
        assert res["screenshot"].startswith("data:image/jpeg;base64,"), name
        assert res["screenshot_path"] and Path(res["screenshot_path"]).exists(), name
        assert Path(res["screenshot_path"]).with_suffix(".json").exists(), name
        assert LOCK_SCREEN_MESSAGE in res["report"], name
        assert res["ocr_text"], name

    tap_mock.assert_not_called()


# ── 2. Anti-false-positive on normal app screens ─────────────────────────────
def test_normal_app_with_clock_numbers_not_misclassified_as_locked():
    # Normal chat / feed app showing timestamps like 15:30 and small status bar 9:41
    normal_cases = [
        [
            _item("9:41", cx=0.12, cy=0.02, w=0.08, h=0.018),
            _item("微信", cx=0.5, cy=0.07, w=0.15, h=0.03),
            _item("15:30", cx=0.5, cy=0.35, w=0.14, h=0.025),
            _item("今天下午开会", cx=0.45, cy=0.42, w=0.45, h=0.03),
        ],
        # Large centered clock alone (e.g. timer/clock app) with no date/lock phrase/keypad
        [
            _item("15:30", cx=0.5, cy=0.25, w=0.35, h=0.08),
            _item("开始计时", cx=0.5, cy=0.72, w=0.25, h=0.04),
        ],
        # Status bar time + date inside a normal calendar/news app (clock is tiny & top-left)
        [
            _item("9:41", cx=0.10, cy=0.02, w=0.08, h=0.018),
            _item("12月30日 星期三", cx=0.5, cy=0.12, w=0.42, h=0.03),
            _item("日程安排", cx=0.5, cy=0.22, w=0.30, h=0.035),
        ],
        # Calculator digits without any passcode/emergency/cancel lock cues
        [
            _item("0", cx=0.82, cy=0.18, w=0.10, h=0.05),
            *_passcode_keypad_items(),
            _item("+", cx=0.88, cy=0.56, w=0.08, h=0.05),
            _item("=", cx=0.88, cy=0.78, w=0.08, h=0.05),
        ],
    ]

    for items in normal_cases:
        assert classify_lock_screen(items) is None
        assert classify_system_popup(items) is None


# ── 3. System update popups hard-stop by default + artifacts + visual style ──
def test_system_update_popups_default_hard_stop_with_artifacts_and_visual_evidence(
    _isolate_guard_and_recovery, caplog
):
    modal_frame = _make_modal_popup_jpeg()
    vis = analyze_popup_visual_style(modal_frame)
    assert vis["analyzed"] is True
    assert vis["dim_background"] is True
    assert vis["centered_card"] is True

    tap_mock = MagicMock()
    popup_cases = [
        (
            "software_update_cn",
            [
                _item("软件更新", cx=0.5, cy=0.40, w=0.30, h=0.04),
                _item("有可用的软件更新 iOS 26.2", cx=0.5, cy=0.47, w=0.60, h=0.04),
                _item("现在更新", cx=0.5, cy=0.56, w=0.28, h=0.04),
                _item("稍后提醒", cx=0.5, cy=0.62, w=0.28, h=0.04),
            ],
            "update",
        ),
        (
            "ios_beta_cn",
            [
                _item("iOS Beta", cx=0.5, cy=0.40, w=0.30, h=0.04),
                _item("现可更新新的 iOS Beta 版本。", cx=0.5, cy=0.48, w=0.62, h=0.04),
                _item("关闭", cx=0.5, cy=0.60, w=0.22, h=0.04),
            ],
            "update",
        ),
        (
            "update_tonight_cn",
            [
                _item("软件更新", cx=0.5, cy=0.39, w=0.30, h=0.04),
                _item("今晚更新", cx=0.5, cy=0.54, w=0.28, h=0.04),
                _item("稍后", cx=0.5, cy=0.61, w=0.20, h=0.04),
            ],
            "auth",
        ),
    ]

    with caplog.at_level(logging.WARNING):
        for name, items, expected_cat in popup_cases:
            res = guard_before_touch(
                f"ios-{name}",
                modal_frame,
                tap_fn=tap_mock,
                ocr_fn=lambda _b, _items=items, **_kw: _ocr_payload(_items),
                artifact_dir=_isolate_guard_and_recovery,
            )
            assert res["ok"] is False, name
            assert res["status"] == TouchStatus.SYSTEM_POPUP.value, name
            assert res["blocked"] is True, name
            assert res["hard_stop"] is True, name
            assert res["tap_executed"] is False, name
            assert res["changed"] is False, name
            assert res["popup"]["category"] == expected_cat, name
            assert res["popup"]["matched_keywords"], name
            assert res["popup"]["buttons"], name
            assert res["popup"]["visual_style"]["centered_card"] is True, name
            assert res["popup"]["visual_style"]["dim_background"] is True, name
            assert res["screenshot"].startswith("data:image/jpeg;base64,"), name
            jpg_path = Path(res["screenshot_path"])
            json_path = jpg_path.with_suffix(".json")
            assert jpg_path.exists() and jpg_path.stat().st_size > 100, name
            assert json_path.exists(), name
            saved_json = json.loads(json_path.read_text(encoding="utf-8"))
            assert saved_json["status"] == "system_popup", name
            assert saved_json["popup"]["category"] == expected_cat, name
            assert "硬停" in res["report"], name

    tap_mock.assert_not_called()
    assert any("screen_guard" in rec.message and "system_popup" in rec.message for rec in caplog.records)


# ── 4. High-risk credential/auth popups ALWAYS hard-stop even when allow_dismiss=True ──
def test_credential_and_auth_popups_hard_stop_even_when_allow_dismiss_enabled(
    _isolate_guard_and_recovery, monkeypatch
):
    frame = _make_modal_popup_jpeg()
    tap_mock = MagicMock()
    monkeypatch.setenv("AGENT_ALLOW_DISMISS_UPDATE_POPUP", "1")

    auth_cases = [
        [
            _item("输入密码以在今晚更新", cx=0.5, cy=0.40, w=0.58, h=0.04),
            _item("稍后", cx=0.5, cy=0.61, w=0.20, h=0.04, confidence=0.99),
        ],
        [
            _item("Apple ID 验证", cx=0.5, cy=0.40, w=0.42, h=0.04),
            _item("请输入 Apple ID 密码以继续", cx=0.5, cy=0.48, w=0.62, h=0.04),
            _item("稍后", cx=0.5, cy=0.61, w=0.20, h=0.04, confidence=0.99),
        ],
        [
            _item("信任此电脑", cx=0.5, cy=0.42, w=0.38, h=0.04),
            _item("不信任", cx=0.32, cy=0.60, w=0.20, h=0.04),
            _item("关闭", cx=0.68, cy=0.60, w=0.20, h=0.04, confidence=0.99),
        ],
        [
            _item("Sign In to iCloud", cx=0.5, cy=0.42, w=0.45, h=0.04),
            _item("Not Now", cx=0.5, cy=0.60, w=0.24, h=0.04, confidence=0.99),
        ],
        [
            _item("软件更新", cx=0.5, cy=0.38, w=0.30, h=0.04),
            _item("今晚更新", cx=0.5, cy=0.52, w=0.28, h=0.04),
            _item("稍后", cx=0.5, cy=0.61, w=0.20, h=0.04, confidence=0.99),
        ],
        [
            _item("Software Update", cx=0.5, cy=0.38, w=0.40, h=0.04),
            _item("Update Tonight", cx=0.5, cy=0.52, w=0.36, h=0.04),
            _item("Remind Me Later", cx=0.5, cy=0.61, w=0.42, h=0.04, confidence=0.99),
        ],
        [
            _item("Software Update", cx=0.5, cy=0.38, w=0.40, h=0.04),
            _item("Install Tonight", cx=0.5, cy=0.52, w=0.36, h=0.04),
            _item("Not Now", cx=0.5, cy=0.61, w=0.26, h=0.04, confidence=0.99),
        ],
    ]

    for items in auth_cases:
        res = guard_before_touch(
            "ios-auth-1",
            frame,
            tap_fn=tap_mock,
            ocr_fn=lambda _b, _items=items, **_kw: _ocr_payload(_items),
            allow_dismiss_update_popup=True,
            artifact_dir=_isolate_guard_and_recovery,
        )
        assert res["ok"] is False
        assert res["status"] == TouchStatus.SYSTEM_POPUP.value
        assert res["blocked"] is True
        assert res["hard_stop"] is True
        assert res["tap_executed"] is False
        assert res["popup"]["category"] == "auth"

    tap_mock.assert_not_called()


# ── 5. Pure update popup safe defer policy & uncertainty hard-stops ──────────
def test_pure_update_popup_safe_defer_clicks_unique_high_conf_button_and_verifies(
    _isolate_guard_and_recovery,
):
    popup_frame = _make_modal_popup_jpeg()
    clean_frame = _make_jpeg()

    popup_items = [
        _item("软件更新", cx=0.5, cy=0.39, w=0.28, h=0.04),
        _item("有可用的软件更新，现可安装 iOS Beta", cx=0.5, cy=0.46, w=0.65, h=0.04),
        _item("现在更新", cx=0.5, cy=0.54, w=0.28, h=0.04, confidence=0.97),
        _item("稍后", cx=0.5, cy=0.62, w=0.18, h=0.04, confidence=0.95),
    ]
    clean_items = [_item("首页", cx=0.5, cy=0.08, w=0.16, h=0.03)]

    taps: List[Dict[str, Any]] = []
    ocr_calls = {"n": 0}

    def _ocr(_img, **_kw):
        ocr_calls["n"] += 1
        return _ocr_payload(popup_items if ocr_calls["n"] == 1 else clean_items)

    res = guard_before_touch(
        "ios-update-ok",
        popup_frame,
        tap_fn=lambda udid, body: taps.append({"udid": udid, **body}),
        capture_fn=lambda _udid: {"bytes": clean_frame, "source": "stream"},
        ocr_fn=_ocr,
        allow_dismiss_update_popup=True,
        post_dismiss_wait=0.0,
        artifact_dir=_isolate_guard_and_recovery,
    )

    assert res["ok"] is True
    assert res["status"] == TouchStatus.UPDATE_POPUP_DISMISSED.value
    assert res["blocked"] is False
    assert res["action_taken"] == "tapped_safe_defer"
    assert res["tapped_button"]["text"] == "稍后"
    assert res["tapped_button"]["cx"] == 0.5
    assert res["tapped_button"]["cy"] == 0.62
    assert res["tapped_button"]["confidence"] == 0.95
    assert "稍后" in res["report"]
    assert "0.5000" in res["report"] and "0.6200" in res["report"]
    assert "0.95" in res["report"]
    assert len(taps) == 1
    assert taps[0] == {"udid": "ios-update-ok", "nx": 0.5, "ny": 0.62}


def test_pure_update_popup_safe_defer_hard_stops_when_popup_persists_or_locks(
    _isolate_guard_and_recovery,
):
    popup_frame = _make_modal_popup_jpeg()
    popup_items = [
        _item("软件更新", cx=0.5, cy=0.39, w=0.28, h=0.04),
        _item("关闭", cx=0.5, cy=0.61, w=0.18, h=0.04, confidence=0.94),
    ]

    # Case A: popup persists after clicking "关闭" -> hard-stop system_popup
    res_still = guard_before_touch(
        "ios-update-persist",
        popup_frame,
        tap_fn=lambda _u, _b: {"ok": True},
        capture_fn=lambda _u: {"bytes": popup_frame, "source": "stream"},
        ocr_fn=lambda _b, **_kw: _ocr_payload(popup_items),
        allow_dismiss_update_popup=True,
        post_dismiss_wait=0.0,
        artifact_dir=_isolate_guard_and_recovery,
    )
    assert res_still["ok"] is False
    assert res_still["status"] == TouchStatus.SYSTEM_POPUP.value
    assert res_still["blocked"] is True
    assert res_still["hard_stop"] is True
    assert res_still["action_taken"] == "tapped_safe_defer_failed"
    assert res_still["tapped_button"]["text"] == "关闭"

    # Case B: lock screen appears after clicking "关闭" -> hard-stop locked
    lock_items = [_item("向上轻扫以解锁", cx=0.5, cy=0.92, w=0.40, h=0.03)]
    calls = {"n": 0}

    def _ocr_to_lock(_b, **_kw):
        calls["n"] += 1
        return _ocr_payload(popup_items if calls["n"] == 1 else lock_items)

    res_lock = guard_before_touch(
        "ios-update-to-lock",
        popup_frame,
        tap_fn=lambda _u, _b: {"ok": True},
        capture_fn=lambda _u: {"bytes": popup_frame, "source": "stream"},
        ocr_fn=_ocr_to_lock,
        allow_dismiss_update_popup=True,
        post_dismiss_wait=0.0,
        artifact_dir=_isolate_guard_and_recovery,
    )
    assert res_lock["ok"] is False
    assert res_lock["status"] == TouchStatus.LOCKED.value
    assert res_lock["locked"] is True
    assert res_lock["blocked"] is True


def test_pure_update_popup_uncertainty_always_hard_stops(_isolate_guard_and_recovery):
    popup_frame = _make_modal_popup_jpeg()
    tap_mock = MagicMock()

    uncertain_cases = [
        # Ambiguous: 2 safe defer buttons present
        (
            "ambiguous_two_buttons",
            [
                _item("软件更新", cx=0.5, cy=0.39, w=0.28, h=0.04),
                _item("稍后", cx=0.34, cy=0.61, w=0.18, h=0.04, confidence=0.95),
                _item("关闭", cx=0.66, cy=0.61, w=0.18, h=0.04, confidence=0.95),
            ],
        ),
        # Low confidence (< 0.85)
        (
            "low_confidence",
            [
                _item("软件更新", cx=0.5, cy=0.39, w=0.28, h=0.04),
                _item("稍后", cx=0.5, cy=0.61, w=0.18, h=0.04, confidence=0.72),
            ],
        ),
        # Only forbidden action buttons ("现在更新" / "今晚更新")
        (
            "only_update_now",
            [
                _item("软件更新", cx=0.5, cy=0.39, w=0.28, h=0.04),
                _item("现在更新", cx=0.5, cy=0.58, w=0.28, h=0.04, confidence=0.98),
            ],
        ),
        (
            "only_update_tonight",
            [
                _item("软件更新", cx=0.5, cy=0.39, w=0.28, h=0.04),
                _item("今晚更新", cx=0.5, cy=0.58, w=0.28, h=0.04, confidence=0.98),
            ],
        ),
        # Button containing forbidden word ("稍后更新")
        (
            "mixed_forbidden_text",
            [
                _item("软件更新", cx=0.5, cy=0.39, w=0.28, h=0.04),
                _item("稍后更新", cx=0.5, cy=0.61, w=0.26, h=0.04, confidence=0.98),
            ],
        ),
    ]

    for name, items in uncertain_cases:
        res = guard_before_touch(
            f"ios-{name}",
            popup_frame,
            tap_fn=tap_mock,
            ocr_fn=lambda _b, _items=items, **_kw: _ocr_payload(_items),
            allow_dismiss_update_popup=True,
            artifact_dir=_isolate_guard_and_recovery,
        )
        assert res["ok"] is False, name
        assert res["status"] == TouchStatus.SYSTEM_POPUP.value, name
        assert res["blocked"] is True, name
        assert res["hard_stop"] is True, name
        assert res["tap_executed"] is False, name

    tap_mock.assert_not_called()


# ── 6. Full integration with TASK-1 touch_recovery & all Agent API routes ────
def test_agent_api_and_task1_integration_blocks_all_touch_entries_and_preserves_unlock(
    _isolate_guard_and_recovery,
):
    udid = "ios-task2-int-1"
    lock_frame = _make_jpeg(bg=(15, 18, 28))
    popup_frame = _make_modal_popup_jpeg()
    clean_frame = _make_jpeg(bg=(240, 240, 245))

    stream = _FakeStream(lock_frame, seq=1)
    esp32_hid_registry.configure({"IOS_ESP32_HID_MAP": f'{{"{udid}":"http://192.0.2.77"}}'})
    hid_client = esp32_hid_registry.get_client(udid)
    assert hid_client is not None

    prev_dev = state.devices.get(udid)
    prev_stream = state.streams.get(udid)
    state.devices[udid] = MobileDevice(
        udid=udid, platform="ios", source="ios", name="iPhone-Guard",
        screen_width=390, screen_height=844, connected=False,
    )
    state.streams[udid] = stream

    current_items: List[Dict[str, Any]] = [
        _item("09:41", cx=0.5, cy=0.22, w=0.35, h=0.09),
        _item("向上轻扫以解锁", cx=0.5, cy=0.92, w=0.40, h=0.03),
    ]
    screen_guard.set_ocr_fn(lambda _b, **_kw: _ocr_payload(current_items))
    register_screen_guard_hook(touch_recovery_guard_hook)

    app = Flask(__name__)
    app.register_blueprint(agent_bp)
    token_user = {"id": 1, "username": "agent-api", "role": "admin", "is_active": 1}
    fake_adapter = _FakeAdapter({udid: MagicMock()})

    try:
        with (
            patch("services.auth_service.current_user", return_value=token_user),
            patch("api.agent_api.get_adapter", return_value=fake_adapter),
            patch("services.ios_control_service.get_adapter", return_value=fake_adapter),
            patch("api.agent_api.reservations.get", return_value={"device_id": udid, "user_id": 1, "username": "agent-api", "expires_at": "2099-01-01 00:00:00"}),
            patch("api.agent_api.reservations.claim", return_value=None),
            patch("api.agent_api.time.sleep", return_value=None),
            patch("services.screen_guard.time.sleep", return_value=None),
            patch("services.touch_recovery.time.sleep", return_value=None),
            patch("services.ios_control_service.time.sleep", return_value=None),
            patch.object(hid_client, "health", return_value={"ok": True, "ble_connected": True, "ble_encrypted": True, "sub_touch": 1}),
            patch.object(hid_client, "release_all", return_value={"ok": True}),
            patch.object(hid_client, "ble_reconnect", return_value={"ok": True}),
            patch.object(hid_client, "tap", return_value={"ok": True}) as mock_tap,
            patch.object(hid_client, "swipe", return_value={"ok": True}) as mock_swipe,
            patch.object(hid_client, "double_tap", return_value={"ok": True}) as mock_dtap,
            patch.object(hid_client, "long_press", return_value={"ok": True}) as mock_lp,
            patch.object(hid_client, "combo", return_value={"ok": True}) as mock_combo,
            patch.object(hid_client, "wake_and_unlock", return_value={"ok": True, "woken": True}) as mock_unlock,
            app.test_client() as client,
        ):
            # 1) Lock screen blocks tap, doubletap, longpress, swipe, tap_check, find(tap=True), batch, hid/heal, touch/recover
            for endpoint, payload in [
                ("tap", {"nx": 0.5, "ny": 0.5}),
                ("doubletap", {"nx": 0.5, "ny": 0.5}),
                ("longpress", {"nx": 0.5, "ny": 0.5, "duration": 0.8}),
                ("swipe", {"nx1": 0.5, "ny1": 0.8, "nx2": 0.5, "ny2": 0.2}),
                ("tap_check", {"nx": 0.5, "ny": 0.5, "include_image": False}),
            ]:
                r = client.post(f"/api/v1/agent/devices/{udid}/{endpoint}", json=payload)
                assert r.status_code == 200, endpoint
                d = r.get_json()["data"]
                assert d["ok"] is False, endpoint
                assert d["status"] == "locked", endpoint
                assert d["locked"] is True, endpoint
                assert d["blocked"] is True, endpoint
                assert d["tap_executed"] is False, endpoint

            # Consecutive failure streak MUST NOT increment when blocked by guard
            assert touch_recovery_service.get_failure_streak(udid) == 0

            # find(tap=True) blocked on lock screen
            r_find = client.post(f"/api/v1/agent/devices/{udid}/find", json={"query": "设置", "tap": True})
            assert r_find.status_code == 200
            d_find = r_find.get_json()["data"]
            assert d_find["ok"] is False
            assert d_find["status"] == "locked"
            assert d_find["tapped"] is False
            assert d_find["blocked"] is True

            # batch aborts at first guarded step and skips remaining steps
            r_batch = client.post(
                f"/api/v1/agent/devices/{udid}/batch",
                json={
                    "steps": [
                        {"action": "sleep", "seconds": 0.0},
                        {"action": "tap", "nx": 0.5, "ny": 0.5},
                        {"action": "swipe", "nx1": 0.5, "ny1": 0.8, "nx2": 0.5, "ny2": 0.2},
                    ],
                    "include_final_image": False,
                },
            )
            assert r_batch.status_code == 200
            d_batch = r_batch.get_json()["data"]
            assert d_batch["ok"] is False
            assert d_batch["status"] == "locked"
            assert d_batch["blocked"] is True
            assert d_batch["stopped_at"] == 1
            assert d_batch["executed"] == 2

            # TASK-1 hid/heal retest & /touch/recover blocked on lock screen
            r_heal = client.post(f"/api/v1/agent/devices/{udid}/hid/heal", json={"full": False, "refresh_zoom": False})
            assert r_heal.status_code == 200
            d_heal = r_heal.get_json()["data"]
            assert d_heal["ok"] is False
            assert d_heal["status"] == "locked"
            assert d_heal["blocked"] is True

            r_rec = client.post(f"/api/v1/agent/devices/{udid}/touch/recover", json={"app": "com.example.app"})
            assert r_rec.status_code == 200
            d_rec = r_rec.get_json()["data"]
            assert d_rec["ok"] is False
            assert d_rec["status"] == "locked"
            assert d_rec["blocked"] is True

            # Zero accidental touches across all blocked calls
            mock_tap.assert_not_called()
            mock_swipe.assert_not_called()
            mock_dtap.assert_not_called()
            mock_lp.assert_not_called()
            mock_combo.assert_not_called()

            # Explicit /hid/unlock is NEVER blocked by lock-screen guard
            r_unlock = client.post(f"/api/v1/agent/devices/{udid}/hid/unlock", json={"passcode": "123456"})
            assert r_unlock.status_code == 200
            mock_unlock.assert_called_once_with("123456")

            # 2) Switch screen to system update popup
            stream._frame = popup_frame
            stream.frame_seq = 2
            current_items[:] = [
                _item("软件更新", cx=0.5, cy=0.39, w=0.28, h=0.04),
                _item("有可用的软件更新", cx=0.5, cy=0.46, w=0.50, h=0.04),
                _item("现在更新", cx=0.5, cy=0.54, w=0.28, h=0.04),
                _item("稍后", cx=0.5, cy=0.62, w=0.18, h=0.04, confidence=0.96),
            ]

            # Default tap_check hard-stops on system_popup without incrementing streak
            r_pop = client.post(
                f"/api/v1/agent/devices/{udid}/tap_check",
                json={"nx": 0.5, "ny": 0.5, "include_image": False},
            )
            assert r_pop.status_code == 200
            d_pop = r_pop.get_json()["data"]
            assert d_pop["ok"] is False
            assert d_pop["status"] == "system_popup"
            assert d_pop["blocked"] is True
            assert d_pop["tap_executed"] is False
            assert d_pop["popup"]["category"] == "update"
            assert d_pop["screenshot"].startswith("data:image/jpeg;base64,")
            assert touch_recovery_service.get_failure_streak(udid) == 0
            mock_tap.assert_not_called()

            # With allow_dismiss_update_popup=True, clicks "稍后" and clears popup
            def _dismiss_on_tap(_nx, _ny):
                stream._frame = clean_frame
                stream.frame_seq = 3
                current_items[:] = [_item("主界面", cx=0.5, cy=0.1, w=0.2, h=0.03)]
                return {"ok": True}

            mock_tap.side_effect = _dismiss_on_tap
            r_dis = client.post(
                f"/api/v1/agent/devices/{udid}/tap_check",
                json={"nx": 0.1, "ny": 0.1, "allow_dismiss_update_popup": True, "include_image": False},
            )
            assert r_dis.status_code == 200
            d_dis = r_dis.get_json()["data"]
            assert d_dis["ok"] is True
            assert d_dis["status"] == "update_popup_dismissed"
            assert d_dis["action_taken"] == "tapped_safe_defer"
            assert d_dis["tapped_button"]["text"] == "稍后"
            assert "稍后" in d_dis["report"]
            mock_tap.assert_called_once_with(0.5, 0.62)

            # 3) skip_guard=True explicitly bypasses guard when requested
            mock_tap.reset_mock()
            mock_tap.side_effect = None
            current_items[:] = [_item("向上轻扫以解锁", cx=0.5, cy=0.92, w=0.40, h=0.03)]
            r_skip = client.post(
                f"/api/v1/agent/devices/{udid}/tap",
                json={"nx": 0.3, "ny": 0.4, "skip_guard": True},
            )
            assert r_skip.status_code == 200
            assert r_skip.get_json()["data"]["via"] == "hid"
            mock_tap.assert_called_once_with(0.3, 0.4)
    finally:
        esp32_hid_registry.configure({})
        if prev_dev is None:
            state.devices.pop(udid, None)
        else:
            state.devices[udid] = prev_dev
        if prev_stream is None:
            state.streams.pop(udid, None)
        else:
            state.streams[udid] = prev_stream


def test_tap_check_reuses_before_raw_without_duplicate_screenshot(_isolate_guard_and_recovery):
    udid = "ios-reuse-frame-1"
    frame = _make_modal_popup_jpeg()
    ctrl = MagicMock()
    ctrl.screenshot.return_value = frame
    prev_dev = state.devices.get(udid)
    state.devices[udid] = MobileDevice(
        udid=udid, platform="ios", source="ios", name="iPhone",
        screen_width=390, screen_height=844, connected=True,
    )
    fake_adapter = _FakeAdapter({udid: ctrl})
    screen_guard.set_ocr_fn(
        lambda _b, **_kw: _ocr_payload([_item("软件更新", cx=0.5, cy=0.4, w=0.3, h=0.04)])
    )
    app = Flask(__name__)
    app.register_blueprint(agent_bp)
    token_user = {"id": 1, "username": "agent-api", "role": "admin", "is_active": 1}

    try:
        with (
            patch("services.auth_service.current_user", return_value=token_user),
            patch("api.agent_api.get_adapter", return_value=fake_adapter),
            patch("services.ios_control_service.get_adapter", return_value=fake_adapter),
            patch("api.agent_api.reservations.get", return_value={"device_id": udid, "user_id": 1, "username": "agent-api", "expires_at": "2099-01-01 00:00:00"}),
            patch("api.agent_api.reservations.claim", return_value=None),
            app.test_client() as client,
        ):
            r = client.post(
                f"/api/v1/agent/devices/{udid}/tap_check",
                json={"nx": 0.5, "ny": 0.5, "include_image": True},
            )
            assert r.status_code == 200
            d = r.get_json()["data"]
            assert d["status"] == "system_popup"
            assert d["blocked"] is True
            # Exactly one screenshot taken (reused by guard + response image)
            assert ctrl.screenshot.call_count == 1
            ctrl.tap.assert_not_called()
    finally:
        if prev_dev is None:
            state.devices.pop(udid, None)
        else:
            state.devices[udid] = prev_dev


# ── 7. Non-macOS / OCR unavailable degradation & fail_closed behavior ────────
def test_non_macos_and_ocr_unavailable_degradation_and_fail_closed(
    _isolate_guard_and_recovery, monkeypatch
):
    frame = _make_jpeg()

    # Simulate Linux CI host (non-darwin)
    with patch("services.screen_guard.sys.platform", "linux"):
        res_open = precheck_frame(frame, udid="linux-1")
        assert res_open["ok"] is True
        assert res_open["guard_status"] == "ocr_unavailable"
        assert res_open["blocked"] is False

        # Explicit fail_closed=True param hard-stops
        res_closed = precheck_frame(frame, udid="linux-1", fail_closed=True)
        assert res_closed["ok"] is False
        assert res_closed["status"] == "ocr_unavailable"
        assert res_closed["guard_status"] == "ocr_unavailable"
        assert res_closed["blocked"] is True
        assert res_closed["hard_stop"] is True
        assert res_closed["tap_executed"] is False

        # Env AGENT_PRECHECK_FAIL_CLOSED=1 hard-stops
        monkeypatch.setenv("AGENT_PRECHECK_FAIL_CLOSED", "1")
        res_env = precheck_frame(frame, udid="linux-1")
        assert res_env["ok"] is False
        assert res_env["blocked"] is True
        assert res_env["guard_status"] == "ocr_unavailable"
        monkeypatch.delenv("AGENT_PRECHECK_FAIL_CLOSED", raising=False)

    # Simulate macOS where BOTH OCR binary and Swift source are missing
    with (
        patch("services.screen_guard.sys.platform", "darwin"),
        patch.object(ocr_service, "_BIN_PATH", Path("/nonexistent/mac_vision_ocr")),
        patch.object(ocr_service, "_SWIFT_SRC", Path("/nonexistent/mac_vision_ocr.swift")),
    ):
        res_nobin = precheck_frame(frame, udid="mac-nobin")
        assert res_nobin["ok"] is True
        assert res_nobin["guard_status"] == "ocr_unavailable"
        assert res_nobin["blocked"] is False

        res_nobin_fc = precheck_frame(frame, udid="mac-nobin", fail_closed=True)
        assert res_nobin_fc["ok"] is False
        assert res_nobin_fc["blocked"] is True
        assert res_nobin_fc["guard_status"] == "ocr_unavailable"

    # Simulate injected OCR raising AppError
    def _boom(_b, **_kw):
        raise AppError(ErrorCode.INTERNAL_ERROR, "Vision OCR crashed")

    res_err_open = precheck_frame(frame, udid="err-1", ocr_fn=_boom)
    assert res_err_open["ok"] is True
    assert res_err_open["guard_status"] == "ocr_unavailable"
    assert res_err_open["blocked"] is False

    res_err_closed = precheck_frame(frame, udid="err-1", ocr_fn=_boom, fail_closed=True)
    assert res_err_closed["ok"] is False
    assert res_err_closed["blocked"] is True
    assert res_err_closed["guard_status"] == "ocr_unavailable"


# ── 8. Recorded frame sequence replay verification ───────────────────────────
def test_frame_sequence_replay_proves_zero_mistap_and_step1_locked(
    _isolate_guard_and_recovery,
):
    """Replay a realistic multi-frame session: locked -> update popup -> auth popup -> clear."""
    replay_frames = [
        ("frame_locked", _make_jpeg(bg=(10, 14, 24)), [_item("向上轻扫以解锁", cx=0.5, cy=0.92, w=0.4, h=0.03)]),
        (
            "frame_update",
            _make_modal_popup_jpeg(),
            [
                _item("软件更新", cx=0.5, cy=0.39, w=0.28, h=0.04),
                _item("现在更新", cx=0.5, cy=0.54, w=0.28, h=0.04),
                _item("稍后", cx=0.5, cy=0.61, w=0.18, h=0.04, confidence=0.95),
            ],
        ),
        (
            "frame_auth",
            _make_modal_popup_jpeg(),
            [
                _item("输入密码以在今晚更新", cx=0.5, cy=0.40, w=0.58, h=0.04),
                _item("稍后", cx=0.5, cy=0.61, w=0.18, h=0.04, confidence=0.99),
            ],
        ),
        ("frame_normal", _make_jpeg(), [_item("设置", cx=0.5, cy=0.08, w=0.15, h=0.03)]),
    ]

    tap_mock = MagicMock()
    outcomes = []
    for label, raw, items in replay_frames:
        res = guard_before_touch(
            "ios-replay-1",
            raw,
            tap_fn=tap_mock,
            ocr_fn=lambda _b, _items=items, **_kw: _ocr_payload(_items),
            allow_dismiss_update_popup=False,
            artifact_dir=_isolate_guard_and_recovery,
            stage=label,
        )
        outcomes.append((label, res["status"], res["blocked"]))

    assert outcomes == [
        ("frame_locked", "locked", True),
        ("frame_update", "system_popup", True),
        ("frame_auth", "system_popup", True),
        ("frame_normal", "ok", False),
    ]
    tap_mock.assert_not_called()
    # Exactly 3 blocked events persisted as paired .jpg + .json files
    jpgs = sorted(_isolate_guard_and_recovery.glob("ios-replay-1-*.jpg"))
    jsons = sorted(_isolate_guard_and_recovery.glob("ios-replay-1-*.json"))
    assert len(jpgs) == 3
    assert len(jsons) == 3


def test_macos_apple_vision_invocation_passes_fast_level_and_zh_en_languages(
    _isolate_guard_and_recovery, tmp_path
):
    frame = _make_modal_popup_jpeg()
    fake_bin = tmp_path / "mac_vision_ocr"
    fake_bin.write_bytes(b"#!/bin/sh\n")

    captured: Dict[str, Any] = {}

    def _fake_run_ocr(img_bytes, *, level="accurate", region=None, languages=None):
        captured["len"] = len(img_bytes)
        captured["level"] = level
        captured["languages"] = list(languages or [])
        return _ocr_payload([
            _item("軟體更新", cx=0.5, cy=0.39, w=0.28, h=0.04),
            _item("稍後提醒", cx=0.5, cy=0.61, w=0.28, h=0.04, confidence=0.92),
        ])

    with (
        patch("services.screen_guard.sys.platform", "darwin"),
        patch.object(ocr_service, "_BIN_PATH", fake_bin),
        patch("services.screen_guard.ocr_service.run_ocr", side_effect=_fake_run_ocr),
    ):
        res = precheck_frame(
            frame,
            udid="mac-vision-1",
            allow_dismiss_update_popup=True,
            artifact_dir=_isolate_guard_and_recovery,
        )

    assert captured["level"] == "fast"
    assert captured["languages"] == ["zh-Hans", "zh-Hant", "en-US"]
    assert res["status"] == "system_popup"
    assert res["popup"]["category"] == "update"
    assert res["defer_candidate"]["text"] == "稍後提醒"


def test_readonly_find_not_blocked_and_batch_tap_text_blocked_on_popup(
    _isolate_guard_and_recovery,
):
    udid = "ios-batch-taptext-1"
    popup_frame = _make_modal_popup_jpeg()
    ctrl = MagicMock()
    ctrl.screenshot.return_value = popup_frame
    prev_dev = state.devices.get(udid)
    state.devices[udid] = MobileDevice(
        udid=udid, platform="ios", source="ios", name="iPhone",
        screen_width=390, screen_height=844, connected=True,
    )
    fake_adapter = _FakeAdapter({udid: ctrl})
    screen_guard.set_ocr_fn(
        lambda _b, **_kw: _ocr_payload([
            _item("软件更新", cx=0.5, cy=0.39, w=0.28, h=0.04),
            _item("现在更新", cx=0.5, cy=0.54, w=0.28, h=0.04),
        ])
    )
    mock_find_hit = {
        "found": True,
        "query": "现在更新",
        "count": 1,
        "best": _item("现在更新", cx=0.5, cy=0.54, w=0.28, h=0.04),
        "matches": [_item("现在更新", cx=0.5, cy=0.54, w=0.28, h=0.04)],
        "engine": "mock_vision",
        "level": "accurate",
        "elapsed_ms": 10,
    }
    app = Flask(__name__)
    app.register_blueprint(agent_bp)
    token_user = {"id": 1, "username": "agent-api", "role": "admin", "is_active": 1}

    try:
        with (
            patch("services.auth_service.current_user", return_value=token_user),
            patch("api.agent_api.get_adapter", return_value=fake_adapter),
            patch("services.ios_control_service.get_adapter", return_value=fake_adapter),
            patch("api.agent_api.reservations.get", return_value={"device_id": udid, "user_id": 1, "username": "agent-api", "expires_at": "2099-01-01 00:00:00"}),
            patch("api.agent_api.reservations.claim", return_value=None),
            patch("api.agent_api.ocr_service.find_text", return_value=mock_find_hit),
            app.test_client() as client,
        ):
            # Read-only /find (tap=False) is NOT blocked
            r_ro = client.post(
                f"/api/v1/agent/devices/{udid}/find",
                json={"query": "现在更新", "tap": False},
            )
            assert r_ro.status_code == 200
            d_ro = r_ro.get_json()["data"]
            assert d_ro["ok"] is True
            assert d_ro["found"] is True
            assert d_ro["tapped"] is False

            # /batch tap_text IS blocked on system_popup with zero taps
            r_bt = client.post(
                f"/api/v1/agent/devices/{udid}/batch",
                json={
                    "steps": [
                        {"action": "tap_text", "text": "现在更新"},
                        {"action": "tap", "nx": 0.5, "ny": 0.5},
                    ],
                    "include_final_image": False,
                },
            )
            assert r_bt.status_code == 200
            d_bt = r_bt.get_json()["data"]
            assert d_bt["ok"] is False
            assert d_bt["status"] == "system_popup"
            assert d_bt["blocked"] is True
            assert d_bt["stopped_at"] == 0
            assert d_bt["executed"] == 1
            ctrl.tap.assert_not_called()
    finally:
        if prev_dev is None:
            state.devices.pop(udid, None)
        else:
            state.devices[udid] = prev_dev


# ── 9. Regression tests for review fixes (on-demand OCR, anti-false-positive, EN parity) ──
def test_macos_missing_binary_with_swift_src_invokes_run_ocr_for_on_demand_compile(
    _isolate_guard_and_recovery, tmp_path
):
    frame = _make_modal_popup_jpeg()
    missing_bin = tmp_path / "missing_mac_vision_ocr"
    fake_swift_src = tmp_path / "mac_vision_ocr.swift"
    fake_swift_src.write_text("// stub swift source\n", encoding="utf-8")

    # 1) When binary is missing but Swift source exists on macOS, screen_guard
    #    must delegate to ocr_service.run_ocr() so _ensure_binary() compiles on demand.
    with (
        patch("services.screen_guard.sys.platform", "darwin"),
        patch.object(ocr_service, "_BIN_PATH", missing_bin),
        patch.object(ocr_service, "_SWIFT_SRC", fake_swift_src),
        patch(
            "services.screen_guard.ocr_service.run_ocr",
            return_value=_ocr_payload([
                _item("软件更新", cx=0.5, cy=0.39, w=0.28, h=0.04),
                _item("稍后", cx=0.5, cy=0.61, w=0.18, h=0.04, confidence=0.95),
            ]),
        ) as mock_run_ocr,
    ):
        res = precheck_frame(frame, udid="mac-ondemand-1", artifact_dir=_isolate_guard_and_recovery)
        mock_run_ocr.assert_called_once()
        assert res["status"] == "system_popup"
        assert res["blocked"] is True

    # 2) If on-demand compilation fails (e.g. swiftc missing), run_ocr raises
    #    AppError and screen_guard degrades to ocr_unavailable (or hard-stops if fail_closed).
    with (
        patch("services.screen_guard.sys.platform", "darwin"),
        patch.object(ocr_service, "_BIN_PATH", missing_bin),
        patch.object(ocr_service, "_SWIFT_SRC", fake_swift_src),
        patch(
            "services.screen_guard.ocr_service.run_ocr",
            side_effect=AppError(ErrorCode.INTERNAL_ERROR, "swiftc not found"),
        ) as mock_run_ocr_fail,
    ):
        res_open = precheck_frame(frame, udid="mac-ondemand-fail")
        res_closed = precheck_frame(frame, udid="mac-ondemand-fail", fail_closed=True)
        assert mock_run_ocr_fail.call_count == 2
        assert res_open["ok"] is True
        assert res_open["guard_status"] == "ocr_unavailable"
        assert res_open["blocked"] is False
        assert res_closed["ok"] is False
        assert res_closed["guard_status"] == "ocr_unavailable"
        assert res_closed["blocked"] is True


def test_unlocked_ios_settings_face_id_and_app_login_not_false_positive(
    _isolate_guard_and_recovery,
):
    normal_frame = _make_jpeg(bg=(242, 242, 247))
    modal_frame = _make_modal_popup_jpeg()

    # 1) Unlocked iOS Settings -> "面容 ID 与密码" must NOT be classified as locked or popup
    settings_face_id_items = [
        _item("9:41", cx=0.10, cy=0.02, w=0.08, h=0.018),
        _item("设置", cx=0.12, cy=0.07, w=0.12, h=0.03),
        _item("面容 ID 与密码", cx=0.50, cy=0.07, w=0.42, h=0.035),
        _item("将面容 ID 用于", cx=0.25, cy=0.16, w=0.36, h=0.025),
        _item("iPhone 解锁", cx=0.24, cy=0.22, w=0.30, h=0.03),
        _item("更改密码", cx=0.22, cy=0.52, w=0.24, h=0.03),
        _item("关闭密码", cx=0.22, cy=0.60, w=0.24, h=0.03),
    ]
    assert classify_lock_screen(settings_face_id_items) is None
    assert classify_system_popup(settings_face_id_items, image_bytes=normal_frame) is None

    # 2) Unlocked normal app referencing Face ID / Touch ID without lock-screen layout -> NOT locked
    app_biometric_items = [
        _item("9:41", cx=0.10, cy=0.02, w=0.08, h=0.018),
        _item("我的账户", cx=0.50, cy=0.08, w=0.24, h=0.03),
        _item("开启 Face ID 快捷登录", cx=0.42, cy=0.30, w=0.52, h=0.03),
        _item("开启触控 ID 支付", cx=0.42, cy=0.38, w=0.46, h=0.03),
    ]
    assert classify_lock_screen(app_biometric_items) is None

    # 3) Real lock screen with large centered top clock + "面容 ID" -> STILL detected as locked
    real_lock_face_id_items = [
        _item("09:41", cx=0.50, cy=0.22, w=0.35, h=0.09),
        _item("面容 ID", cx=0.50, cy=0.52, w=0.24, h=0.035),
    ]
    lock_hit = classify_lock_screen(real_lock_face_id_items)
    assert lock_hit is not None
    assert lock_hit["locked"] is True

    # 4) Ordinary app login/payment forms with "请输入密码" / "Enter password" -> NOT system_popup
    app_login_cn = [
        _item("9:41", cx=0.10, cy=0.02, w=0.08, h=0.018),
        _item("账号登录", cx=0.50, cy=0.14, w=0.28, h=0.04),
        _item("请输入手机号", cx=0.45, cy=0.28, w=0.44, h=0.035),
        _item("请输入密码", cx=0.45, cy=0.38, w=0.40, h=0.035),
        _item("登录", cx=0.50, cy=0.52, w=0.60, h=0.05),
        _item("忘记密码", cx=0.72, cy=0.60, w=0.22, h=0.03),
    ]
    app_login_en = [
        _item("9:41", cx=0.10, cy=0.02, w=0.08, h=0.018),
        _item("Welcome Back", cx=0.50, cy=0.15, w=0.42, h=0.04),
        _item("Email address", cx=0.45, cy=0.30, w=0.44, h=0.035),
        _item("Enter password", cx=0.45, cy=0.40, w=0.44, h=0.035),
        _item("Sign In", cx=0.50, cy=0.54, w=0.60, h=0.05),
    ]
    assert classify_system_popup(app_login_cn, image_bytes=normal_frame) is None
    assert classify_system_popup(app_login_en, image_bytes=normal_frame) is None

    # 5) "输入密码" WITH dimmed centered modal popup visual style -> MUST hard-stop as auth
    modal_pw_items = [
        _item("输入密码", cx=0.50, cy=0.42, w=0.30, h=0.04),
        _item("请确认以继续操作", cx=0.50, cy=0.49, w=0.48, h=0.035),
        _item("取消", cx=0.35, cy=0.60, w=0.18, h=0.04),
    ]
    modal_hit = classify_system_popup(modal_pw_items, image_bytes=modal_frame)
    assert modal_hit is not None
    assert modal_hit["category"] == "auth"

    res_modal = guard_before_touch(
        "ios-modal-pw",
        modal_frame,
        tap_fn=MagicMock(),
        ocr_fn=lambda _b, **_kw: _ocr_payload(modal_pw_items),
        allow_dismiss_update_popup=True,
        artifact_dir=_isolate_guard_and_recovery,
    )
    assert res_modal["ok"] is False
    assert res_modal["status"] == TouchStatus.SYSTEM_POPUP.value
    assert res_modal["hard_stop"] is True
    assert res_modal["popup"]["category"] == "auth"

    # 6) "输入密码" WITH system update context (even on plain frame) -> MUST hard-stop as auth
    sys_ctx_pw_items = [
        _item("软件更新", cx=0.50, cy=0.38, w=0.30, h=0.04),
        _item("请输入密码以继续", cx=0.50, cy=0.46, w=0.48, h=0.035),
        _item("稍后", cx=0.50, cy=0.60, w=0.18, h=0.04, confidence=0.98),
    ]
    sys_hit = classify_system_popup(sys_ctx_pw_items, image_bytes=normal_frame)
    assert sys_hit is not None
    assert sys_hit["category"] == "auth"

    # 7) "Enter password" WITH iOS system alert button pair ("Cancel" + "OK") -> MUST hard-stop as auth
    alert_btn_pw_items = [
        _item("Enter password", cx=0.50, cy=0.42, w=0.40, h=0.04),
        _item("Cancel", cx=0.34, cy=0.60, w=0.20, h=0.04),
        _item("OK", cx=0.66, cy=0.60, w=0.16, h=0.04),
    ]
    alert_hit = classify_system_popup(alert_btn_pw_items, image_bytes=normal_frame)
    assert alert_hit is not None
    assert alert_hit["category"] == "auth"
