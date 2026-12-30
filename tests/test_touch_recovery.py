"""Acceptance & unit tests for TASK-1: layered touch failure diagnosis, post-heal
real touch retest (no fake ok), Zero-WDA app restart without 409, 3-step auto
recovery ladder, screen_guard_hook seam, and JSONL diagnostic log replay."""

from __future__ import annotations

import io
import json
import time
from typing import List, Optional, Tuple
from unittest.mock import MagicMock, patch

import pytest
from flask import Flask
from PIL import Image, ImageDraw

from api.agent_api import _build_device_status, bp as agent_bp
from ios.esp32_hid import ESP32HidRegistry, esp32_hid_registry
from ios.go_ios import GoIOS
from services.device_models import MobileDevice
from services.encoded_stream import EncodedStreamSession
from services.ios_control_service import IOSControlService, ios_control_service
from services.runtime_state import state
from services.stream_bridge import StreamSession
from services.touch_recovery import (
    MANUAL_BLUETOOTH_ACTION,
    TouchStatus,
    touch_recovery_service,
)
from utils.app_errors import AppError, ErrorCode


def _make_jpeg(fill: Tuple[int, int, int] = (20, 20, 30), patch_rect=None) -> bytes:
    img = Image.new("RGB", (320, 640), fill)
    if patch_rect is not None:
        ImageDraw.Draw(img).rectangle(patch_rect[0], fill=patch_rect[1])
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=85)
    return buf.getvalue()


class _FakeStream:
    """Controllable stream session exposing frame_seq & latest_frame_info."""

    def __init__(self, initial_jpeg: bytes, *, seq: int = 1, stale: bool = False) -> None:
        self._jpeg = initial_jpeg
        self._seq = seq
        self._ts = time.monotonic()
        self.stale = stale
        self.expired = False

    def set_frame(self, jpeg: bytes, *, advance_seq: bool = True) -> None:
        self._jpeg = jpeg
        self._ts = time.monotonic()
        if advance_seq:
            self._seq += 1

    @property
    def frame_seq(self) -> int:
        return self._seq

    def latest_frame_info(self, max_age: float = 5.0):
        if self.expired:
            return None
        return (self._jpeg, self._seq, self._ts)

    def latest_jpeg(self, max_age: float = 5.0):
        info = self.latest_frame_info(max_age=max_age)
        return info[0] if info is not None else None


@pytest.fixture(autouse=True)
def _isolated_touch_recovery(tmp_path):
    """Isolate touch_recovery_service state & JSONL log path for every test."""
    prev_log = touch_recovery_service._log_path
    prev_thresh = touch_recovery_service._failure_threshold
    prev_hook = touch_recovery_service.get_screen_guard_hook()
    touch_recovery_service.clear_streaks()
    touch_recovery_service.set_diagnostics_log_path(tmp_path / "touch_diagnostics.jsonl")
    touch_recovery_service.set_failure_threshold(2)
    touch_recovery_service.set_screen_guard_hook(None)
    IOSControlService._foreground_apps.clear()
    yield tmp_path / "touch_diagnostics.jsonl"
    touch_recovery_service.clear_streaks()
    touch_recovery_service.set_diagnostics_log_path(prev_log)
    touch_recovery_service.set_failure_threshold(prev_thresh)
    touch_recovery_service.set_screen_guard_hook(prev_hook)
    IOSControlService._foreground_apps.clear()


# ── 1. ESP32HidRegistry.status firmware health fields & sub_touch ────
def test_esp32_hid_status_preserves_firmware_fields_and_sub_touch_gate():
    reg = ESP32HidRegistry()
    reg.configure({"IOS_ESP32_HID_MAP": '{"ios-sub-1":"http://192.0.2.99"}'})
    client = reg.get_client("ios-sub-1")
    assert client is not None

    health_payload = {
        "ok": True,
        "ble_connected": True,
        "ble_encrypted": True,
        "ble_bonded": True,
        "ble_name": "UMH-SUB",
        "fw_version": "2.1-heal-ota",
        "rssi": -38,
        "sub_touch": 0,
        "sub_kbd": 1,
        "sub_consumer": 1,
        "touch_active": True,
        "tx_count": 128,
        "last_notify_status": 13,
        "ble_reconnects": 4,
    }
    with patch.object(client, "health", return_value=health_payload):
        st = reg.status("ios-sub-1", refresh=True)

    assert st["sub_touch"] == 0
    assert st["sub_kbd"] == 1
    assert st["sub_consumer"] == 1
    assert st["touch_active"] is True
    assert st["tx_count"] == 128
    assert st["last_notify_status"] == 13
    assert st["ble_reconnects"] == 4

    # _build_device_status must now mark touch_ready=False when sub_touch == 0
    dev = MobileDevice(udid="ios-sub-1", platform="ios", source="ios", name="iPhone", connected=True)
    with (
        patch("api.agent_api.ios_control_service.hid_status", return_value=st),
        patch("api.agent_api.reservations.get", return_value=None),
    ):
        built = _build_device_status(dev)
    assert built["touch_ready"] is False

    # And touch_ready=True once sub_touch == 1
    st_ok = {**st, "sub_touch": 1, "touch_active": False}
    with (
        patch("api.agent_api.ios_control_service.hid_status", return_value=st_ok),
        patch("api.agent_api.reservations.get", return_value=None),
    ):
        built_ok = _build_device_status(dev)
    assert built_ok["touch_ready"] is True

    # Unconfigured device keeps all keys with None defaults
    unconf = reg.status("nonexistent-udid")
    for k in ("sub_touch", "sub_kbd", "sub_consumer", "touch_active", "tx_count", "last_notify_status", "ble_reconnects"):
        assert k in unconf
        assert unconf[k] is None


# ── 2. StreamSession & EncodedStreamSession frame_seq / latest_frame_info ─
def test_stream_sessions_expose_frame_seq_and_keep_latest_jpeg_compat():
    frame_a = _make_jpeg((10, 10, 10))
    frame_b = _make_jpeg((200, 10, 10))
    frames = iter([frame_a, frame_b])

    provider = MagicMock()
    provider.name = "fake_mjpeg"
    provider.health.return_value = True
    provider.get_frame_size.return_value = (320, 640)

    def _read():
        try:
            return next(frames)
        except StopIteration:
            sess._stop.set()
            return None

    provider.read_frame.side_effect = _read
    sess = StreamSession("ios-seq-1", provider, max_fps=60)
    sess.start()
    sess._thread.join(timeout=2)

    assert sess.frame_seq == 2
    info = sess.latest_frame_info(max_age=5.0)
    assert info is not None
    jpeg, seq, ts = info
    assert jpeg == frame_b
    assert seq == 2
    assert ts > 0
    assert sess.latest_jpeg(max_age=5.0) == frame_b
    assert sess.latest_frame_info(max_age=-1.0) is None
    assert sess.latest_jpeg(max_age=-1.0) is None

    # EncodedStreamSession exposes frame_seq property & latest_frame_info
    transport = MagicMock()
    transport.name = "hevc"
    enc = EncodedStreamSession("ios-enc-1", transport)
    assert enc.frame_seq == 0
    assert enc.latest_frame_info(max_age=5.0) is None
    assert enc.latest_jpeg(max_age=5.0) is None


# ── 3. hid_heal MUST NOT return fake ok when real retest is unchanged ────
def test_hid_heal_refuses_fake_ok_when_ble_connected_but_retest_unchanged(
    _isolated_touch_recovery,
):
    udid = "ios-fake-ok-1"
    frame_static = _make_jpeg((40, 40, 50))
    stream = _FakeStream(frame_static, seq=1)

    esp32_hid_registry.configure({"IOS_ESP32_HID_MAP": f'{{"{udid}":"http://192.0.2.41"}}'})
    client_obj = esp32_hid_registry.get_client(udid)
    assert client_obj is not None

    prev_dev = state.devices.get(udid)
    prev_stream = state.streams.get(udid)
    state.devices[udid] = MobileDevice(
        udid=udid, platform="ios", source="ios", name="iPhone",
        local_wda_port=None, connected=True, screen_width=390, screen_height=844,
    )
    state.streams[udid] = stream

    # Stream keeps delivering fresh frames (seq increments) with identical pixels -> real touch dead
    def _fresh_static_swipe(*_args, **_kwargs):
        stream.set_frame(frame_static, advance_seq=True)
        return {"ok": True}

    fake_adapter = MagicMock()
    try:
        with (
            patch("services.ios_control_service.get_adapter", return_value=fake_adapter),
            patch("services.ios_control_service.time.sleep"),
            patch("services.touch_recovery.time.sleep"),
            patch.object(client_obj, "health", return_value={
                "ok": True, "ble_connected": True, "ble_encrypted": True,
                "ble_name": "UMH-1", "fw_version": "2.1", "sub_touch": 1, "tx_count": 10,
            }),
            patch.object(client_obj, "release_all", return_value={"ok": True}),
            patch.object(client_obj, "ble_reconnect", return_value={"ok": True}),
            patch.object(client_obj, "swipe", side_effect=_fresh_static_swipe) as mock_swipe,
        ):
            res = ios_control_service.hid_heal(udid, full=True, refresh_zoom=False)

        assert res["hid_ok"] is True
        assert res["ble_ok"] is True
        # CRITICAL CONTRACT: BLE connected + unchanged retest MUST NOT return ok=True
        assert res["ok"] is False
        assert res["touch_verified"] is False
        assert res["status"] == TouchStatus.HEAL_RETEST_FAILED.value
        assert res["retest"]["changed"] is False
        mock_swipe.assert_called_once()

        # Diagnostic log recorded this heal failure
        records = touch_recovery_service.read_diagnostics(udid)
        assert len(records) == 1
        assert records[0]["final_status"] == TouchStatus.HEAL_RETEST_FAILED.value

        # Now test stream_stale during heal retest (seq does NOT advance)
        def _stale_swipe(*_args, **_kwargs):
            return {"ok": True}

        with (
            patch("services.ios_control_service.get_adapter", return_value=fake_adapter),
            patch("services.ios_control_service.time.sleep"),
            patch("services.touch_recovery.time.sleep"),
            patch.object(client_obj, "health", return_value={
                "ok": True, "ble_connected": True, "ble_encrypted": True,
                "ble_name": "UMH-1", "fw_version": "2.1", "sub_touch": 1,
            }),
            patch.object(client_obj, "release_all", return_value={"ok": True}),
            patch.object(client_obj, "ble_reconnect", return_value={"ok": True}),
            patch.object(client_obj, "swipe", side_effect=_stale_swipe),
        ):
            res_stale = ios_control_service.hid_heal(udid, full=True, refresh_zoom=False)

        assert res_stale["ok"] is False
        assert res_stale["touch_verified"] is False
        assert res_stale["status"] == TouchStatus.STREAM_STALE.value

        # Now test custom retest_point tap succeeding -> ok=True
        frame_changed = _make_jpeg((40, 40, 50), patch_rect=((100, 200, 220, 440), (250, 90, 60)))

        def _changing_tap(*_args, **_kwargs):
            stream.set_frame(frame_changed, advance_seq=True)
            return {"ok": True}

        stream.set_frame(frame_static, advance_seq=True)
        with (
            patch("services.ios_control_service.get_adapter", return_value=fake_adapter),
            patch("services.ios_control_service.time.sleep"),
            patch("services.touch_recovery.time.sleep"),
            patch.object(client_obj, "health", return_value={
                "ok": True, "ble_connected": True, "ble_encrypted": True,
                "ble_name": "UMH-1", "fw_version": "2.1", "sub_touch": 1,
            }),
            patch.object(client_obj, "release_all", return_value={"ok": True}),
            patch.object(client_obj, "ble_reconnect", return_value={"ok": True}),
            patch.object(client_obj, "tap", side_effect=_changing_tap) as mock_tap,
        ):
            res_ok = ios_control_service.hid_heal(
                udid, full=True, refresh_zoom=False, retest_point=(0.5, 0.5)
            )

        assert res_ok["ok"] is True
        assert res_ok["touch_verified"] is True
        assert res_ok["status"] == TouchStatus.OK.value
        assert res_ok["retest"]["probe"] == "tap_point"
        mock_tap.assert_called_once()
    finally:
        if prev_dev is None:
            state.devices.pop(udid, None)
        else:
            state.devices[udid] = prev_dev
        if prev_stream is None:
            state.streams.pop(udid, None)
        else:
            state.streams[udid] = prev_stream


# ── 4. Layered diagnosis: device_touch_dead / app_touch_dead / page_frozen / stream_stale
def test_layered_diagnosis_classifications():
    udid = "ios-diag-1"
    frame_app = _make_jpeg((30, 30, 40))
    frame_cc = _make_jpeg((30, 30, 40), patch_rect=((20, 80, 300, 560), (220, 220, 235)))
    frame_home = _make_jpeg((60, 140, 220))
    stream = _FakeStream(frame_app, seq=10)

    esp32_hid_registry.configure({"IOS_ESP32_HID_MAP": f'{{"{udid}":"http://192.0.2.42"}}'})
    client_obj = esp32_hid_registry.get_client(udid)
    assert client_obj is not None

    prev_dev = state.devices.get(udid)
    prev_stream = state.streams.get(udid)
    state.devices[udid] = MobileDevice(
        udid=udid, platform="ios", source="ios", name="iPhone",
        local_wda_port=None, connected=True, screen_width=390, screen_height=844,
    )
    state.streams[udid] = stream

    healthy_hid = {
        "ok": True, "ble_connected": True, "ble_encrypted": True,
        "sub_touch": 1, "sub_kbd": 1, "sub_consumer": 1,
        "touch_active": False, "tx_count": 50, "ble_reconnects": 0,
    }
    try:
        # Case A: stream_stale (frame expired)
        stream.expired = True
        with patch.object(client_obj, "health", return_value=healthy_hid):
            d_stale = touch_recovery_service.diagnose_failure(udid, caller_app="com.demo.app", wait_s=0)
        assert d_stale["status"] == TouchStatus.STREAM_STALE.value
        assert d_stale["layer"] == "stream"
        stream.expired = False

        # Case B: device_touch_dead (system touch probe produces no change despite fresh frames)
        def _dead_swipe(*_a, **_kw):
            stream.set_frame(frame_app, advance_seq=True)
            return {"ok": True}

        with (
            patch("services.touch_recovery.time.sleep"),
            patch.object(client_obj, "health", return_value=healthy_hid),
            patch.object(client_obj, "swipe", side_effect=_dead_swipe),
        ):
            d_dev = touch_recovery_service.diagnose_failure(udid, caller_app="com.demo.app", wait_s=0)
        assert d_dev["status"] == TouchStatus.DEVICE_TOUCH_DEAD.value
        assert d_dev["layer"] == "device"
        assert d_dev["foreground"] == {"bundle_id": "com.demo.app", "source": "caller"}

        # Case C: app_touch_dead (system touch probe opens Control Center cleanly)
        def _working_cc_swipe(x1, y1, x2, y2, **_kw):
            if y1 < 0.2:
                stream.set_frame(frame_cc, advance_seq=True)
            else:
                stream.set_frame(frame_app, advance_seq=True)
            return {"ok": True}

        with (
            patch("services.touch_recovery.time.sleep"),
            patch.object(client_obj, "health", return_value=healthy_hid),
            patch.object(client_obj, "swipe", side_effect=_working_cc_swipe),
        ):
            d_app = touch_recovery_service.diagnose_failure(udid, caller_app="com.demo.app", wait_s=0)
        assert d_app["status"] == TouchStatus.APP_TOUCH_DEAD.value
        assert d_app["layer"] == "app"
        assert d_app["evidence"]["system_probe_changed"] is True

        # Case D: page_frozen (system touch + home work, yet app stays dead after re-enter & restart)
        fake_goios = MagicMock()
        fake_goios.is_available.return_value = True
        fake_goios.launch_app.return_value = (True, "launched")
        fake_adapter = MagicMock()
        fake_adapter.platform = "ios"
        fake_adapter.use_goios = True
        fake_adapter.goios = fake_goios

        def _frozen_tap(*_a, **_kw):
            stream.set_frame(frame_app, advance_seq=True)
            return {"ok": True}

        def _home_combo(*_a, **_kw):
            stream.set_frame(frame_home, advance_seq=True)
            return {"ok": True}

        def _relaunch(*_a, **_kw):
            stream.set_frame(frame_app, advance_seq=True)
            return (True, "launched")

        fake_goios.launch_app.side_effect = _relaunch

        with (
            patch("services.ios_control_service.get_adapter", return_value=fake_adapter),
            patch("services.ios_control_service.time.sleep"),
            patch("services.touch_recovery.time.sleep"),
            patch.object(client_obj, "health", return_value=healthy_hid),
            patch.object(client_obj, "release_all", return_value={"ok": True}),
            patch.object(client_obj, "ble_reconnect", return_value={"ok": True}),
            patch.object(client_obj, "swipe", side_effect=_working_cc_swipe),
            patch.object(client_obj, "tap", side_effect=_frozen_tap),
            patch.object(client_obj, "combo", side_effect=_home_combo),
        ):
            rec_frozen = touch_recovery_service.recover(
                udid,
                retest_point=(0.5, 0.5),
                caller_app="com.demo.frozen",
                wait_s=0,
                settle_s=0,
            )

        assert rec_frozen["ok"] is False
        assert rec_frozen["status"] == TouchStatus.PAGE_FROZEN.value
        assert rec_frozen["diagnosis"]["layer"] == "page"
        assert rec_frozen["needs_human"] is True
        assert rec_frozen["failed_at_step"] == 3
        assert rec_frozen["manual_action"] == MANUAL_BLUETOOTH_ACTION
        assert [s["step"] for s in rec_frozen["ladder_steps"]] == [1, 2, 3]
    finally:
        if prev_dev is None:
            state.devices.pop(udid, None)
        else:
            state.devices[udid] = prev_dev
        if prev_stream is None:
            state.streams.pop(udid, None)
        else:
            state.streams[udid] = prev_stream


# ── 5. Xiaoxiang checkout single-app touch dead -> Step 3 recovery (zero 409) ─
def test_xiaoxiang_checkout_single_app_touch_dead_recovers_at_step3_zero_409(
    _isolated_touch_recovery,
):
    """Reproduce the real Xiaoxiang checkout single-app touch freeze on Zero-WDA:
      - Tap 1 -> unchanged (streak=1)
      - Tap 2 -> triggers layered diagnosis (app_touch_dead) + 3-step ladder:
          Step 1: hid_heal (BLE + system probe ok, in-app tap still dead -> fails)
          Step 2: combo cmd+h (home changes) + go-ios launch (in-app tap still dead -> fails)
          Step 3: go-ios launch --kill-existing (Zero-WDA, ZERO 409!) -> in-app tap works!
      - Returns ok=True, status='recovered', recovered_at_step=3, logs JSONL entry.
    """
    udid = "ios-xiaoxiang-01"
    bundle_id = "com.sankuai.grocery"

    frame_checkout = _make_jpeg((245, 245, 245), patch_rect=((180, 560, 310, 620), (30, 180, 70)))
    frame_cc = _make_jpeg((30, 30, 40), patch_rect=((20, 60, 300, 560), (200, 210, 225)))
    frame_home = _make_jpeg((45, 110, 195))
    frame_paid = _make_jpeg((245, 245, 245), patch_rect=((30, 120, 290, 480), (255, 170, 30)))

    stream = _FakeStream(frame_checkout, seq=1)
    esp32_hid_registry.configure({"IOS_ESP32_HID_MAP": f'{{"{udid}":"http://192.0.2.55"}}'})
    client_obj = esp32_hid_registry.get_client(udid)
    assert client_obj is not None

    app_state = {"restarted": False}
    prev_dev = state.devices.get(udid)
    prev_stream = state.streams.get(udid)
    state.devices[udid] = MobileDevice(
        udid=udid, platform="ios", source="ios", name="iPhone Zero-WDA",
        local_wda_port=None, connected=True, screen_width=390, screen_height=844,
    )
    state.streams[udid] = stream

    fake_goios = MagicMock()
    fake_goios.is_available.return_value = True

    def _goios_launch(u, bid, *, kill_existing=False, timeout=20):
        assert u == udid and bid == bundle_id
        if kill_existing:
            app_state["restarted"] = True
        stream.set_frame(frame_checkout, advance_seq=True)
        return (True, "ok")

    fake_goios.launch_app.side_effect = _goios_launch
    fake_adapter = MagicMock()
    fake_adapter.platform = "ios"
    fake_adapter.use_goios = True
    fake_adapter.goios = fake_goios
    fake_adapter.is_zero_wda.return_value = True
    # Ensure WDA controller() would raise 409 if mistakenly called
    fake_adapter.controller.side_effect = AppError(ErrorCode.WDA_NOT_RUNNING, "no WDA")

    def _sim_tap(*_a, **_kw):
        if app_state["restarted"]:
            stream.set_frame(frame_paid, advance_seq=True)
        else:
            stream.set_frame(frame_checkout, advance_seq=True)
        return {"ok": True}

    def _sim_swipe(x1, y1, x2, y2, **_kw):
        if y1 < 0.2:
            stream.set_frame(frame_cc, advance_seq=True)
        else:
            stream.set_frame(frame_checkout, advance_seq=True)
        return {"ok": True}

    def _sim_combo(mods, key, **_kw):
        assert mods == ["cmd"] and key == "h"
        stream.set_frame(frame_home, advance_seq=True)
        return {"ok": True}

    app = Flask(__name__)
    app.register_blueprint(agent_bp)
    token_user = {"id": 1, "username": "agent-api", "role": "admin", "is_active": 1}

    try:
        with (
            patch("services.auth_service.current_user", return_value=token_user),
            patch("api.agent_api.get_adapter", return_value=fake_adapter),
            patch("services.ios_control_service.get_adapter", return_value=fake_adapter),
            patch("api.agent_api.reservations.get", return_value={"user_id": 1, "username": "agent-api", "expires_at": "2099-01-01T00:00:00"}),
            patch("api.agent_api.time.sleep"),
            patch("services.ios_control_service.time.sleep"),
            patch("services.touch_recovery.time.sleep"),
            patch.object(client_obj, "health", return_value={
                "ok": True, "ble_connected": True, "ble_encrypted": True,
                "ble_name": "UMH-XX", "fw_version": "2.1", "sub_touch": 1, "tx_count": 200,
            }),
            patch.object(client_obj, "release_all", return_value={"ok": True}),
            patch.object(client_obj, "ble_reconnect", return_value={"ok": True}),
            patch.object(client_obj, "tap", side_effect=_sim_tap),
            patch.object(client_obj, "swipe", side_effect=_sim_swipe),
            patch.object(client_obj, "combo", side_effect=_sim_combo),
            app.test_client() as client,
        ):
            # 0. Open app on Zero-WDA -> 200 via go-ios (zero 409) & caches foreground app
            r_open = client.post(f"/api/v1/agent/devices/{udid}/open_app", json={"app": bundle_id})
            assert r_open.status_code == 200, r_open.get_json()
            assert r_open.get_json()["data"]["method"] == "go_ios"

            # 1. First tap_check on checkout button -> unchanged, streak=1 (does NOT recover yet)
            r1 = client.post(
                f"/api/v1/agent/devices/{udid}/tap_check",
                json={"nx": 0.82, "ny": 0.93, "wait": 0.1, "include_image": False},
            )
            assert r1.status_code == 200
            d1 = r1.get_json()["data"]
            assert d1["changed"] is False
            assert d1["status"] == TouchStatus.UNCHANGED.value
            assert d1["consecutive_unchanged"] == 1

            # 2. Second consecutive unchanged tap_check -> layered diagnosis + 3-step ladder -> Step 3 recovers!
            r2 = client.post(
                f"/api/v1/agent/devices/{udid}/tap_check",
                json={"nx": 0.82, "ny": 0.93, "wait": 0.1, "include_image": False},
            )
            assert r2.status_code == 200, r2.get_json()
            d2 = r2.get_json()["data"]
            assert d2["ok"] is True
            assert d2["status"] == TouchStatus.RECOVERED.value
            assert d2["recovered_at_step"] == 3
            assert d2["needs_human"] is False
            assert d2["consecutive_unchanged"] == 0
            assert d2["foreground"] == {"bundle_id": bundle_id, "source": "cache"}
            assert d2["diagnosis"]["status"] == TouchStatus.APP_TOUCH_DEAD.value
            assert [s["step"] for s in d2["ladder_steps"]] == [1, 2, 3]
            assert d2["ladder_steps"][0]["ok"] is False
            assert d2["ladder_steps"][1]["ok"] is False
            assert d2["ladder_steps"][1]["home_changed"] is True
            assert d2["ladder_steps"][2]["ok"] is True
            assert d2["ladder_steps"][2]["restart"]["method"] == "go_ios_kill_existing"

            # 3. Verify diagnostics endpoint replays the JSONL entry cleanly
            r_diag = client.get(f"/api/v1/agent/devices/{udid}/touch/diagnostics?limit=10")
            assert r_diag.status_code == 200
            diag_data = r_diag.get_json()["data"]
            assert diag_data["count"] == 1
            rec = diag_data["records"][0]
            assert rec["udid"] == udid
            assert rec["app"] == {"bundle_id": bundle_id, "source": "cache"}
            assert rec["diagnosis_status"] == TouchStatus.APP_TOUCH_DEAD.value
            assert rec["recovered_at_step"] == 3
            assert rec["final_status"] == TouchStatus.RECOVERED.value
            assert rec["needs_human"] is False
            assert rec["heal_before_retest"] is not None
            assert rec["heal_after_retest"] is not None
            assert len(rec["ladder_steps"]) == 3
    finally:
        if prev_dev is None:
            state.devices.pop(udid, None)
        else:
            state.devices[udid] = prev_dev
        if prev_stream is None:
            state.streams.pop(udid, None)
        else:
            state.streams[udid] = prev_stream


# ── 6. All 3 steps fail -> needs_human=True + Bluetooth toggle action ────
def test_all_three_steps_fail_escalates_to_human_and_handles_unknown_app(
    _isolated_touch_recovery,
):
    udid = "ios-dead-all-3"
    frame_static = _make_jpeg((15, 15, 25))
    stream = _FakeStream(frame_static, seq=1)

    esp32_hid_registry.configure({"IOS_ESP32_HID_MAP": f'{{"{udid}":"http://192.0.2.66"}}'})
    client_obj = esp32_hid_registry.get_client(udid)
    assert client_obj is not None

    prev_dev = state.devices.get(udid)
    prev_stream = state.streams.get(udid)
    state.devices[udid] = MobileDevice(
        udid=udid, platform="ios", source="ios", name="iPhone Dead",
        local_wda_port=None, connected=True, screen_width=390, screen_height=844,
    )
    state.streams[udid] = stream

    def _still_dead(*_a, **_kw):
        stream.set_frame(frame_static, advance_seq=True)
        return {"ok": True}

    fake_adapter = MagicMock()
    fake_adapter.platform = "ios"
    fake_adapter.use_goios = False

    try:
        with (
            patch("services.ios_control_service.get_adapter", return_value=fake_adapter),
            patch("services.ios_control_service.time.sleep"),
            patch("services.touch_recovery.time.sleep"),
            patch.object(client_obj, "health", return_value={
                "ok": True, "ble_connected": True, "ble_encrypted": True,
                "sub_touch": 1, "tx_count": 5,
            }),
            patch.object(client_obj, "release_all", return_value={"ok": True}),
            patch.object(client_obj, "ble_reconnect", return_value={"ok": True}),
            patch.object(client_obj, "swipe", side_effect=_still_dead),
            patch.object(client_obj, "combo", side_effect=_still_dead),
        ):
            # Foreground app is unknown -> Steps 2 and 3 must skip cleanly with reason='unknown_app'
            res = touch_recovery_service.recover(udid, wait_s=0, settle_s=0)

        assert res["ok"] is False
        assert res["status"] == TouchStatus.DEVICE_TOUCH_DEAD.value
        assert res["needs_human"] is True
        assert res["failed_at_step"] == 3
        assert res["recovered_at_step"] is None
        assert res["manual_action"] == MANUAL_BLUETOOTH_ACTION
        assert "蓝牙总开关" in res["manual_action"]
        assert res["foreground"] == {"bundle_id": "", "source": "unknown"}
        assert len(res["ladder_steps"]) == 3
        assert res["ladder_steps"][0]["ok"] is False
        assert res["ladder_steps"][1]["skipped"] is True
        assert res["ladder_steps"][1]["reason"] == "unknown_app"
        assert res["ladder_steps"][2]["skipped"] is True
        assert res["ladder_steps"][2]["reason"] == "unknown_app"

        # Verify JSONL log on disk has every required key
        raw_lines = _isolated_touch_recovery.read_text(encoding="utf-8").strip().splitlines()
        assert len(raw_lines) == 1
        entry = json.loads(raw_lines[0])
        required_keys = {
            "ts", "udid", "app", "diagnosis_status", "heal_before_retest",
            "heal_after_retest", "ladder_steps", "recovered_at_step",
            "final_status", "needs_human", "manual_action",
        }
        assert required_keys.issubset(entry.keys())
        assert entry["needs_human"] is True
        assert entry["manual_action"] == MANUAL_BLUETOOTH_ACTION
    finally:
        if prev_dev is None:
            state.devices.pop(udid, None)
        else:
            state.devices[udid] = prev_dev
        if prev_stream is None:
            state.streams.pop(udid, None)
        else:
            state.streams[udid] = prev_stream


# ── 7. Zero-WDA open_app / close_app / restart_app & go-ios / HID fallback ─
def test_zero_wda_open_close_restart_and_goios_wrappers():
    # Direct GoIOS wrapper unit check
    g = GoIOS()
    with patch.object(g, "run", return_value=(0, '{"msg":"launched"}', "")) as mock_run:
        ok, _ = g.launch_app("UDID-1", "com.example.app", kill_existing=True, timeout=20)
        assert ok is True
        mock_run.assert_called_once_with(["launch", "com.example.app", "--kill-existing"], udid="UDID-1", timeout=20)
    with patch.object(g, "run", return_value=(0, "", "")) as mock_run2:
        ok, _ = g.kill_app("UDID-1", "com.example.app", timeout=15)
        assert ok is True
        mock_run2.assert_called_once_with(["kill", "com.example.app"], udid="UDID-1", timeout=15)
    with patch.object(g, "run", return_value=(0, '{"level":"error","err":"not found"}', "")):
        ok, _ = g.launch_app("UDID-1", "com.missing.app")
        assert ok is False

    udid = "ios-zwda-app-1"
    esp32_hid_registry.configure({"IOS_ESP32_HID_MAP": f'{{"{udid}":"http://192.0.2.77"}}'})
    client_obj = esp32_hid_registry.get_client(udid)
    assert client_obj is not None

    prev_dev = state.devices.get(udid)
    state.devices[udid] = MobileDevice(
        udid=udid, platform="ios", source="ios", name="iPhone Zero-WDA",
        local_wda_port=None, connected=True,
    )

    fake_goios = MagicMock()
    fake_goios.is_available.return_value = True
    fake_goios.launch_app.side_effect = [(False, "flag unsupported"), (True, "ok")]
    fake_goios.kill_app.return_value = (True, "killed")

    fake_adapter = MagicMock()
    fake_adapter.platform = "ios"
    fake_adapter.use_goios = True
    fake_adapter.goios = fake_goios
    fake_adapter.is_zero_wda.return_value = True
    fake_adapter.controller.side_effect = AppError(ErrorCode.WDA_NOT_RUNNING, "no WDA")

    try:
        # restart_app falls back from --kill-existing to kill + launch
        with (
            patch("services.ios_control_service.get_adapter", return_value=fake_adapter),
            patch("services.ios_control_service.time.sleep"),
        ):
            r = ios_control_service.restart_app(udid, "com.example.shop")
        assert r["method"] == "go_ios_kill_launch"
        assert r["restarted"] is True
        fake_goios.kill_app.assert_called_once_with(udid, "com.example.shop")

        # terminate_app via go-ios clears foreground cache
        with patch("services.ios_control_service.get_adapter", return_value=fake_adapter):
            t = ios_control_service.terminate_app(udid, "com.example.shop")
        assert t["method"] == "go_ios"
        assert ios_control_service.get_foreground_app(udid)["source"] == "unknown"

        # When go-ios unavailable & HID available -> HID fallback (combo cmd+h + Spotlight)
        fake_goios.is_available.return_value = False
        with (
            patch("services.ios_control_service.get_adapter", return_value=fake_adapter),
            patch("services.ios_control_service.time.sleep"),
            patch.object(client_obj, "health", return_value={"ok": True, "ble_connected": True, "ble_encrypted": True}),
            patch.object(client_obj, "combo", return_value={"ok": True}) as m_combo,
            patch.object(client_obj, "key", return_value={"ok": True}) as m_key,
            patch.object(client_obj, "input_text", return_value={"ok": True}) as m_text,
        ):
            hl = ios_control_service.launch_app(udid, "com.sankuai.grocery")
            assert hl["method"] == "hid_fallback"
            assert hl["query"] == "grocery"
            m_combo.assert_called_with(["cmd"], "h", hold_ms=40)
            m_key.assert_any_call("spotlight")
            m_text.assert_called_once_with("grocery")

            ht = ios_control_service.terminate_app(udid, "com.sankuai.grocery")
            assert ht["method"] == "hid_fallback"

        # When NO WDA, NO go-ios, and NO HID -> preserves original WDA_NOT_RUNNING (409)
        udid_no_routes = "ios-no-routes-409"
        state.devices[udid_no_routes] = MobileDevice(
            udid=udid_no_routes, platform="ios", source="ios", name="iPhone Bare",
            local_wda_port=None, connected=False,
        )
        try:
            with patch("services.ios_control_service.get_adapter", return_value=fake_adapter):
                with pytest.raises(AppError) as exc_info:
                    ios_control_service.launch_app(udid_no_routes, "com.example.bare")
            assert exc_info.value.code == ErrorCode.WDA_NOT_RUNNING
            assert exc_info.value.http_status == 409
        finally:
            state.devices.pop(udid_no_routes, None)
    finally:
        if prev_dev is None:
            state.devices.pop(udid, None)
        else:
            state.devices[udid] = prev_dev


# ── 8. screen_guard_hook seam blocks touch immediately ───────────────────
def test_screen_guard_hook_blocks_tap_check_heal_retest_and_recover():
    udid = "ios-guard-1"
    frame = _make_jpeg((10, 10, 10))
    stream = _FakeStream(frame, seq=1)

    esp32_hid_registry.configure({"IOS_ESP32_HID_MAP": f'{{"{udid}":"http://192.0.2.88"}}'})
    client_obj = esp32_hid_registry.get_client(udid)
    assert client_obj is not None

    prev_dev = state.devices.get(udid)
    prev_stream = state.streams.get(udid)
    state.devices[udid] = MobileDevice(
        udid=udid, platform="ios", source="ios", name="iPhone Locked",
        local_wda_port=None, connected=True, screen_width=390, screen_height=844,
    )
    state.streams[udid] = stream

    seen_stages: List[str] = []

    def _lock_guard(dev_udid, raw_jpeg, **kwargs):
        seen_stages.append(str(kwargs.get("stage") or ""))
        assert dev_udid == udid
        assert raw_jpeg == frame
        return {"status": TouchStatus.LOCKED.value, "reason": "lock_screen_detected"}

    touch_recovery_service.set_screen_guard_hook(_lock_guard)

    app = Flask(__name__)
    app.register_blueprint(agent_bp)
    token_user = {"id": 1, "username": "agent-api", "role": "admin", "is_active": 1}
    fake_adapter = MagicMock()
    fake_adapter.is_zero_wda.return_value = True

    try:
        with (
            patch("services.auth_service.current_user", return_value=token_user),
            patch("api.agent_api.get_adapter", return_value=fake_adapter),
            patch("services.ios_control_service.get_adapter", return_value=fake_adapter),
            patch("api.agent_api.reservations.get", return_value={"user_id": 1, "username": "agent-api", "expires_at": "2099-01-01T00:00:00"}),
            patch("services.ios_control_service.time.sleep"),
            patch.object(client_obj, "health", return_value={"ok": True, "ble_connected": True, "ble_encrypted": True, "sub_touch": 1}),
            patch.object(client_obj, "release_all", return_value={"ok": True}),
            patch.object(client_obj, "ble_reconnect", return_value={"ok": True}),
            patch.object(client_obj, "tap") as mock_tap,
            patch.object(client_obj, "swipe") as mock_swipe,
            patch.object(client_obj, "combo") as mock_combo,
            app.test_client() as client,
        ):
            # tap_check blocked -> zero taps sent
            r_tc = client.post(
                f"/api/v1/agent/devices/{udid}/tap_check",
                json={"nx": 0.5, "ny": 0.5, "include_image": False},
            )
            assert r_tc.status_code == 200
            d_tc = r_tc.get_json()["data"]
            assert d_tc["ok"] is False
            assert d_tc["blocked"] is True
            assert d_tc["status"] == TouchStatus.LOCKED.value

            # hid_heal retest blocked -> zero swipes/taps sent
            r_heal = client.post(
                f"/api/v1/agent/devices/{udid}/hid/heal",
                json={"full": False, "refresh_zoom": False},
            )
            assert r_heal.status_code == 200
            d_heal = r_heal.get_json()["data"]
            assert d_heal["ok"] is False
            assert d_heal["blocked"] is True
            assert d_heal["status"] == TouchStatus.LOCKED.value

            # /touch/recover blocked -> zero touches sent
            r_rec = client.post(
                f"/api/v1/agent/devices/{udid}/touch/recover",
                json={"app": "com.example.app"},
            )
            assert r_rec.status_code == 200
            d_rec = r_rec.get_json()["data"]
            assert d_rec["ok"] is False
            assert d_rec["blocked"] is True
            assert d_rec["status"] == TouchStatus.LOCKED.value

            mock_tap.assert_not_called()
            mock_swipe.assert_not_called()
            mock_combo.assert_not_called()
            assert "tap_check" in seen_stages
            assert "heal_retest" in seen_stages
    finally:
        if prev_dev is None:
            state.devices.pop(udid, None)
        else:
            state.devices[udid] = prev_dev
        if prev_stream is None:
            state.streams.pop(udid, None)
        else:
            state.streams[udid] = prev_stream

# ── 9. Step 1 & Step 2 recovery, auto_recover=False, stream_stale tap_check, /touch/recover ─
def test_step1_step2_recovery_stream_stale_and_recover_endpoint(
    _isolated_touch_recovery,
):
    udid = "ios-steps-12"
    frame_a = _make_jpeg((25, 25, 35))
    frame_cc = _make_jpeg((25, 25, 35), patch_rect=((20, 60, 300, 560), (220, 220, 230)))
    frame_home = _make_jpeg((70, 150, 220))
    frame_ok = _make_jpeg((25, 25, 35), patch_rect=((60, 150, 260, 480), (50, 220, 90)))
    stream = _FakeStream(frame_a, seq=1)

    esp32_hid_registry.configure({"IOS_ESP32_HID_MAP": f'{{"{udid}":"http://192.0.2.91"}}'})
    client_obj = esp32_hid_registry.get_client(udid)
    assert client_obj is not None

    prev_dev = state.devices.get(udid)
    prev_stream = state.streams.get(udid)
    state.devices[udid] = MobileDevice(
        udid=udid, platform="ios", source="ios", name="iPhone Steps",
        local_wda_port=None, connected=True, screen_width=390, screen_height=844,
    )
    state.streams[udid] = stream

    fake_goios = MagicMock()
    fake_goios.is_available.return_value = True
    fake_goios.launch_app.return_value = (True, "ok")
    fake_adapter = MagicMock()
    fake_adapter.platform = "ios"
    fake_adapter.use_goios = True
    fake_adapter.goios = fake_goios
    fake_adapter.is_zero_wda.return_value = True

    app = Flask(__name__)
    app.register_blueprint(agent_bp)
    token_user = {"id": 1, "username": "agent-api", "role": "admin", "is_active": 1}

    try:
        # 1) tap_check stream_stale (frame_seq does NOT advance)
        with (
            patch("services.auth_service.current_user", return_value=token_user),
            patch("api.agent_api.get_adapter", return_value=fake_adapter),
            patch("services.ios_control_service.get_adapter", return_value=fake_adapter),
            patch("api.agent_api.reservations.get", return_value={"user_id": 1, "username": "agent-api", "expires_at": "2099-01-01T00:00:00"}),
            patch("api.agent_api.time.sleep"),
            patch.object(client_obj, "health", return_value={"ok": True, "ble_connected": True, "ble_encrypted": True, "sub_touch": 1}),
            patch.object(client_obj, "tap", return_value={"ok": True}),
            app.test_client() as client,
        ):
            r_stale = client.post(
                f"/api/v1/agent/devices/{udid}/tap_check",
                json={"nx": 0.5, "ny": 0.5, "include_image": False},
            )
            assert r_stale.status_code == 200
            d_stale = r_stale.get_json()["data"]
            assert d_stale["ok"] is False
            assert d_stale["status"] == TouchStatus.STREAM_STALE.value
            assert d_stale["diagnosis"]["layer"] == "stream"

        # 2) Step 1 recovery via POST /touch/recover (BLE was dead before heal, works after heal)
        healed = {"flag": False}

        def _health_toggle(*_a, **_kw):
            return {
                "ok": True, "ble_connected": True, "ble_encrypted": True,
                "sub_touch": 1 if healed["flag"] else 0, "tx_count": 10,
            }

        def _ble_rec(*_a, **_kw):
            healed["flag"] = True
            return {"ok": True}

        def _swipe_step1(x1, y1, x2, y2, **_kw):
            if healed["flag"] and y1 < 0.2:
                stream.set_frame(frame_cc, advance_seq=True)
            else:
                stream.set_frame(frame_a, advance_seq=True)
            return {"ok": True}

        with (
            patch("services.auth_service.current_user", return_value=token_user),
            patch("api.agent_api.get_adapter", return_value=fake_adapter),
            patch("services.ios_control_service.get_adapter", return_value=fake_adapter),
            patch("api.agent_api.reservations.get", return_value={"user_id": 1, "username": "agent-api", "expires_at": "2099-01-01T00:00:00"}),
            patch("services.ios_control_service.time.sleep"),
            patch("services.touch_recovery.time.sleep"),
            patch.object(client_obj, "health", side_effect=_health_toggle),
            patch.object(client_obj, "release_all", return_value={"ok": True}),
            patch.object(client_obj, "ble_reconnect", side_effect=_ble_rec),
            patch.object(client_obj, "swipe", side_effect=_swipe_step1),
            app.test_client() as client,
        ):
            r_rec1 = client.post(
                f"/api/v1/agent/devices/{udid}/touch/recover",
                json={"app": "com.example.step1", "wait": 0.05, "settle": 0.0},
            )
            assert r_rec1.status_code == 200
            d_rec1 = r_rec1.get_json()["data"]
            assert d_rec1["ok"] is True
            assert d_rec1["status"] == TouchStatus.RECOVERED.value
            assert d_rec1["recovered_at_step"] == 1

        # 3) Step 2 recovery: Step 1 in-app tap fails, Home + re-open fixes in-app tap
        reentered = {"flag": False}

        def _tap_step2(*_a, **_kw):
            stream.set_frame(frame_ok if reentered["flag"] else frame_a, advance_seq=True)
            return {"ok": True}

        def _swipe_cc(x1, y1, x2, y2, **_kw):
            stream.set_frame(frame_cc if y1 < 0.2 else frame_a, advance_seq=True)
            return {"ok": True}

        def _combo_home(*_a, **_kw):
            stream.set_frame(frame_home, advance_seq=True)
            return {"ok": True}

        def _reopen_launch(*_a, **_kw):
            reentered["flag"] = True
            stream.set_frame(frame_a, advance_seq=True)
            return (True, "ok")

        fake_goios.launch_app.side_effect = _reopen_launch
        with (
            patch("services.ios_control_service.get_adapter", return_value=fake_adapter),
            patch("services.ios_control_service.time.sleep"),
            patch("services.touch_recovery.time.sleep"),
            patch.object(client_obj, "health", return_value={"ok": True, "ble_connected": True, "ble_encrypted": True, "sub_touch": 1}),
            patch.object(client_obj, "release_all", return_value={"ok": True}),
            patch.object(client_obj, "ble_reconnect", return_value={"ok": True}),
            patch.object(client_obj, "swipe", side_effect=_swipe_cc),
            patch.object(client_obj, "tap", side_effect=_tap_step2),
            patch.object(client_obj, "combo", side_effect=_combo_home),
        ):
            rec2 = touch_recovery_service.recover(
                udid, retest_point=(0.5, 0.5), caller_app="com.example.step2", wait_s=0, settle_s=0
            )
        assert rec2["ok"] is True
        assert rec2["status"] == TouchStatus.RECOVERED.value
        assert rec2["recovered_at_step"] == 2
        assert [s["step"] for s in rec2["ladder_steps"]] == [1, 2]

        # 4) JSONL replay returns all records for this udid in order and filters other devices out
        touch_recovery_service.write_diagnostic_log(
            udid="other-device",
            app={"bundle_id": "com.other", "source": "caller"},
            diagnosis_status="app_touch_dead",
            heal_before_retest={},
            heal_after_retest={},
            ladder_steps=[],
            recovered_at_step=None,
            final_status="app_touch_dead",
            needs_human=True,
            manual_action=MANUAL_BLUETOOTH_ACTION,
        )
        replayed = touch_recovery_service.read_diagnostics(udid, limit=50)
        assert len(replayed) == 3
        assert all(r["udid"] == udid for r in replayed)
        assert [r["final_status"] for r in replayed] == ["stream_stale", "recovered", "recovered"]
        assert [r["recovered_at_step"] for r in replayed] == [None, 1, 2]
    finally:
        if prev_dev is None:
            state.devices.pop(udid, None)
        else:
            state.devices[udid] = prev_dev
        if prev_stream is None:
            state.streams.pop(udid, None)
        else:
            state.streams[udid] = prev_stream
