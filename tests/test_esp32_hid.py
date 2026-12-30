"""Unit tests for ESP32-S3 BLE HID client, registry, routing, and API routes."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from ios.esp32_hid import (
    ESP32HidClient,
    ESP32HidRegistry,
    esp32_hid_registry,
    is_pure_ascii_hid,
    parse_hid_map,
    text_to_pinyin_keystrokes,
)
from ios.screen_transport.policy import resolve_screen_provider
from services.ios_control_service import IOSControlService
from services.runtime_state import state
from utils.app_errors import AppError, ErrorCode


@pytest.fixture(autouse=True)
def _reset_global_registry():
    esp32_hid_registry.configure({})
    yield
    esp32_hid_registry.configure({})


def test_parse_hid_map_json_and_csv():
    assert parse_hid_map("") == {}
    assert parse_hid_map('{"ios-test-1": "http://192.0.2.10/", "ios-test-2": "192.0.2.11"}') == {
        "ios-test-1": "http://192.0.2.10",
        "ios-test-2": "http://192.0.2.11",
    }
    assert parse_hid_map("ios-test-1=http://192.0.2.10/, ios-test-2=192.0.2.11") == {
        "ios-test-1": "http://192.0.2.10",
        "ios-test-2": "http://192.0.2.11",
    }


def test_is_pure_ascii_hid():
    assert is_pure_ascii_hid("hello 123!\n\t") is True
    assert is_pure_ascii_hid("你好") is False
    assert is_pure_ascii_hid("abc你好") is False


def test_text_to_pinyin_keystrokes():
    assert text_to_pinyin_keystrokes("你好") == "nihao "
    assert text_to_pinyin_keystrokes("你好123") == "nihao 123"
    assert text_to_pinyin_keystrokes("hello") == "hello"
    assert text_to_pinyin_keystrokes("测试，ok") == "ceshi ,ok"


def test_humanize_jitter_and_zero_wda_policy():
    det = ESP32HidClient("http://192.0.2.10", humanize=False)
    assert det._jitter_xy(0.5, 0.5) == (0.5, 0.5)

    hum = ESP32HidClient("http://192.0.2.10", humanize=True)
    pts = [hum._jitter_xy(0.5, 0.5, radius=0.005) for _ in range(10)]
    assert all(0.0 <= x <= 1.0 and 0.0 <= y <= 1.0 for x, y in pts)
    assert any(p != (0.5, 0.5) for p in pts)

    # Zero-WDA forces AVFoundation even on iOS 27.4
    assert resolve_screen_provider("auto", "27.4", avfoundation_enabled=True, zero_wda=True) == "avfoundation"
    assert resolve_screen_provider("hevc", "27.4", avfoundation_enabled=True, zero_wda=True) == "avfoundation"
    assert resolve_screen_provider("auto", "27.4", avfoundation_enabled=True, zero_wda=False) == "hevc"


def test_client_disables_env_proxy_and_formats_payloads():
    client = ESP32HidClient("192.0.2.10/", timeout=2.5)
    assert client.base_url == "http://192.0.2.10"
    assert client._session.trust_env is False

    fake_resp = MagicMock(status_code=200, content=b'{"ok":true}')
    fake_resp.json.return_value = {"ok": True}
    with patch.object(client._session, "request", return_value=fake_resp) as req:
        client.tap(1.4, -0.2, hold_ms=50)
        assert req.call_args.args[:2] == ("POST", "http://192.0.2.10/tap")
        assert req.call_args.kwargs["json"] == {"nx": 1.0, "ny": 0.0, "hold_ms": 50}

        client.swipe(0.2, 0.9, 0.2, 0.1, duration_ms=250, hold_end_ms=100)
        assert req.call_args.kwargs["json"] == {
            "nx1": 0.2, "ny1": 0.9, "nx2": 0.2, "ny2": 0.1,
            "duration_ms": 250, "hold_end_ms": 100,
        }

        client.scroll(v_delta=300.0, h_delta=0.0)
        assert req.call_args.args[:2] == ("POST", "http://192.0.2.10/rel_move")
        assert req.call_args.kwargs["json"]["wheel"] == -5

        client.combo(["cmd", "shift"], "n", hold_ms=60)
        assert req.call_args.args[:2] == ("POST", "http://192.0.2.10/combo")
        assert req.call_args.kwargs["json"] == {"modifiers": ["cmd", "shift"], "key": "n", "hold_ms": 60}


def test_client_503_ble_not_connected_raises_app_error():
    client = ESP32HidClient("http://192.0.2.10")
    resp = MagicMock(status_code=503, content=b'{"ok":false,"error":"ble_not_connected"}')
    resp.json.return_value = {"ok": False, "error": "ble_not_connected"}
    with patch.object(client._session, "request", return_value=resp):
        with pytest.raises(AppError) as exc_info:
            client.tap(0.5, 0.5)
    assert exc_info.value.code == ErrorCode.INTERNAL_ERROR
    assert "Bluetooth" in exc_info.value.message


def test_registry_modes_and_health_cache():
    reg = ESP32HidRegistry()
    reg.configure({"IOS_ESP32_HID_MAP": '{"ios-test-1":"http://192.0.2.10"}'})
    client = reg.get_client("ios-test-1")
    assert client is not None

    with patch.object(
        client,
        "health",
        return_value={
            "ok": True,
            "ble_connected": True,
            "ble_encrypted": True,
            "ble_bonded": True,
            "ble_name": "UMH-TEST",
            "fw_version": "1.3-enc-ota",
            "rssi": -25,
        },
    ) as h:
        st1 = reg.status("ios-test-1")
        st2 = reg.status("ios-test-1")
        assert st1["active_channel"] == "hid"
        assert st1["ble_name"] == "UMH-TEST"
        assert st2["online"] is True
        assert h.call_count == 1  # served from TTL cache

        assert reg.should_use_hid("ios-test-1") is True
        reg.set_mode("ios-test-1", "wda")
        assert reg.should_use_hid("ios-test-1") is False
        assert reg.status("ios-test-1")["active_channel"] == "wda"
        reg.set_mode("ios-test-1", "hid")
        assert reg.should_use_hid("ios-test-1") is True

    with pytest.raises(AppError):
        reg.set_mode("ios-test-1", "invalid")
    with pytest.raises(AppError):
        reg.set_mode("unknown-udid", "auto")


def test_control_service_routes_to_hid_with_contain_fit():
    svc = IOSControlService()
    esp32_hid_registry.configure({"IOS_ESP32_HID_MAP": '{"ios-test-1":"http://192.0.2.10"}'})
    client = esp32_hid_registry.get_client("ios-test-1")
    assert client is not None

    with (
        patch.object(client, "health", return_value={"ok": True, "ble_connected": True}),
        patch.object(client, "tap", return_value={"ok": True}) as mock_tap,
        patch.object(client, "double_tap", return_value={"ok": True}) as mock_dt,
        patch.object(client, "long_press", return_value={"ok": True}) as mock_lp,
        patch.object(client, "swipe", return_value={"ok": True}) as mock_sw,
        patch.object(client, "input_text", return_value={"ok": True}) as mock_type,
        patch.object(client, "key", return_value={"ok": True}) as mock_key,
        patch.object(client, "wake_and_unlock", return_value={"ok": True, "woken": True, "typed_passcode": False}) as mock_wake,
        patch("services.ios_control_service.get_adapter") as mock_adapter,
    ):
        # Portrait contain-fit inside a 400x400 box with a 200x400 video (x offset=100, content_w=200)
        res = svc.tap(
            "ios-test-1",
            {"x": 200, "y": 100, "display_width": 400, "display_height": 400, "video_width": 200, "video_height": 400},
            skip_sync=True,
        )
        assert res["via"] == "hid"
        assert res["nx"] == pytest.approx(0.5, abs=1e-3)
        assert res["ny"] == pytest.approx(0.25, abs=1e-3)
        mock_tap.assert_called_once()
        mock_adapter.assert_not_called()

        # Landscape contain-fit (1024x768 inside 1024x1024 -> y offset=128)
        res_ls = svc.double_tap(
            "ios-test-1",
            {"x": 512, "y": 128, "display_width": 1024, "display_height": 1024, "video_width": 1024, "video_height": 768},
            skip_sync=True,
        )
        assert res_ls["via"] == "hid"
        assert res_ls["nx"] == pytest.approx(0.5, abs=1e-3)
        assert res_ls["ny"] == pytest.approx(0.0, abs=1e-3)
        mock_dt.assert_called_once()

        svc.long_press("ios-test-1", {"nx": 0.3, "ny": 0.4, "duration": 0.6}, skip_sync=True)
        mock_lp.assert_called_once_with(0.3, 0.4, duration_ms=600)

        svc.swipe("ios-test-1", {"nx1": 0.5, "ny1": 0.9, "nx2": 0.5, "ny2": 0.2, "duration": 0.25}, skip_sync=True)
        mock_sw.assert_called_once_with(0.5, 0.9, 0.5, 0.2, duration_ms=250, hold_end_ms=0)

        assert svc.input_text("ios-test-1", {"text": "abc123"}, skip_sync=True)["via"] == "hid"
        mock_type.assert_called_once_with("abc123")

        assert svc.key("ios-test-1", "switch_lang", skip_sync=True)["via"] == "hid"
        mock_key.assert_called_with("switch_lang")

        assert svc.button("ios-test-1", "home", skip_sync=True)["via"] == "hid"
        mock_key.assert_called_with("menu")

        assert svc.button("ios-test-1", "wake", skip_sync=True)["via"] == "hid"
        mock_wake.assert_called_once()

        # Default Chinese input uses Pinyin keystrokes via HID
        res_py = svc.input_text("ios-test-1", {"text": "测试"}, skip_sync=True)
        assert res_py["via"] == "hid_pinyin"
        assert res_py["pinyin"] == "ceshi "
        mock_type.assert_called_with("ceshi ")

        # Explicit paste mode uses WDA pasteboard when local_wda_port is present
        from services.device_models import MobileDevice
        prev_dev = state.devices.get("ios-test-1")
        state.devices["ios-test-1"] = MobileDevice(
            udid="ios-test-1", platform="ios", source="ios", name="iPhone",
            local_wda_port=18100, connected=True,
        )
        try:
            fake_ctrl = MagicMock()
            mock_adapter.return_value.controller.return_value = fake_ctrl
            res_cjk = svc.input_text("ios-test-1", {"text": "测试", "method": "paste"}, skip_sync=True)
            assert res_cjk["via"] == "hid_wda_paste"
            fake_ctrl.set_pasteboard.assert_called_once_with("测试")
            mock_key.assert_called_with("paste")

            # Zero-WDA paste falls back to host Universal Clipboard (pbcopy) + Cmd+V
            state.devices["ios-test-1"].local_wda_port = None
            with patch("services.ios_control_service.set_host_clipboard", return_value=True) as mock_pb, \
                 patch("services.ios_control_service.time.sleep"):
                res_hp = svc.input_text("ios-test-1", {"text": "测试", "method": "paste"}, skip_sync=True)
                assert res_hp["via"] == "hid_host_paste"
                mock_pb.assert_called_once_with("测试")
                mock_key.assert_called_with("paste")
        finally:
            if prev_dev is None:
                state.devices.pop("ios-test-1", None)
            else:
                state.devices["ios-test-1"] = prev_dev


def test_control_service_auto_fallback_to_wda_on_hid_error():
    from services.device_models import MobileDevice

    svc = IOSControlService()
    esp32_hid_registry.configure({"IOS_ESP32_HID_MAP": '{"ios-test-1":"http://192.0.2.10"}'})
    client = esp32_hid_registry.get_client("ios-test-1")
    assert client is not None

    prev_dev = state.devices.get("ios-test-1")
    state.devices["ios-test-1"] = MobileDevice(
        udid="ios-test-1", platform="ios", source="ios", name="iPhone",
        local_wda_port=18100, connected=True,
    )
    fake_ctrl = MagicMock()
    fake_ctrl.get_window_size.return_value = (400, 800)
    try:
        with (
            patch.object(client, "health", return_value={"ok": True, "ble_connected": True}),
            patch.object(client, "tap", side_effect=AppError(ErrorCode.INTERNAL_ERROR, "timeout")),
            patch("services.ios_control_service.get_adapter") as mock_adapter,
        ):
            mock_adapter.return_value.controller.return_value = fake_ctrl
            res = svc.tap("ios-test-1", {"nx": 0.5, "ny": 0.5}, skip_sync=True)
            assert res == {"x": 200, "y": 400}
            fake_ctrl.tap.assert_called_once_with(200, 400)
    finally:
        if prev_dev is None:
            state.devices.pop("ios-test-1", None)
        else:
            state.devices["ios-test-1"] = prev_dev


def test_zero_wda_disconnected_hid_raises_friendly_error():
    from services.device_models import MobileDevice

    svc = IOSControlService()
    esp32_hid_registry.configure({"IOS_ESP32_HID_MAP": '{"ios-test-1":"http://192.0.2.10"}'})
    client = esp32_hid_registry.get_client("ios-test-1")
    assert client is not None

    prev_dev = state.devices.get("ios-test-1")
    state.devices["ios-test-1"] = MobileDevice(
        udid="ios-test-1", platform="ios", source="ios", name="iPhone",
        local_wda_port=None, connected=True,
    )
    try:
        with (
            patch.object(
                client,
                "health",
                return_value={"ok": True, "ble_connected": False, "ble_name": "UMH-TEST 2.0"},
            ),
            patch("services.ios_control_service.get_adapter") as mock_adapter,
        ):
            with pytest.raises(AppError) as exc_info:
                svc.tap("ios-test-1", {"nx": 0.5, "ny": 0.5}, skip_sync=True)
            assert "ESP32-HID 蓝牙未连接" in exc_info.value.message
            assert "UMH-TEST 2.0" in exc_info.value.message
            mock_adapter.return_value.controller.assert_not_called()
    finally:
        if prev_dev is None:
            state.devices.pop("ios-test-1", None)
        else:
            state.devices["ios-test-1"] = prev_dev


def test_touch_drops_concurrent_move_and_delivers_up_after():
    import threading

    client = ESP32HidClient("http://192.0.2.10")
    entered_down = threading.Event()
    release_down = threading.Event()
    order: list[int] = []
    order_lock = threading.Lock()

    def fake_request(method, path, payload=None, *, timeout=None):
        act = payload["action"]
        if act == 0:
            entered_down.set()
            release_down.wait(timeout=2.0)
        with order_lock:
            order.append(act)
        return {"ok": True}

    results: dict[str, dict] = {}
    with patch.object(client, "_request", side_effect=fake_request):
        t_down = threading.Thread(target=lambda: results.setdefault("down", client.touch(0.2, 0.2, 0)))
        t_down.start()
        assert entered_down.wait(timeout=2.0)

        # MOVE while DOWN is in-flight must drop immediately without blocking.
        res_move = client.touch(0.4, 0.4, 2)
        assert res_move == {"ok": True, "dropped": True}

        # UP while DOWN is in-flight must wait and be delivered strictly after DOWN.
        t_up = threading.Thread(target=lambda: results.setdefault("up", client.touch(0.6, 0.6, 1)))
        t_up.start()
        # Give t_up a moment to block on the lock.
        threading.Event().wait(0.05)
        assert order == []

        release_down.set()
        t_down.join(timeout=2.0)
        t_up.join(timeout=2.0)

    assert order == [0, 1]
    assert results["down"] == {"ok": True}
    assert results["up"] == {"ok": True}


def test_registry_status_coalesces_concurrent_health_probes():
    import threading

    reg = ESP32HidRegistry()
    reg.configure({"IOS_ESP32_HID_MAP": '{"ios-test-1":"http://192.0.2.10"}'})
    client = reg.get_client("ios-test-1")
    assert client is not None

    entered = threading.Event()
    release = threading.Event()
    calls = 0
    calls_lock = threading.Lock()

    def slow_health(timeout=1.5):
        nonlocal calls
        with calls_lock:
            calls += 1
        entered.set()
        release.wait(timeout=2.0)
        return {
            "ok": True,
            "ble_connected": True,
            "ble_name": "UMH-COALESCE",
            "fw_version": "2.0-touch-ota",
            "rssi": -22,
        }

    barrier = threading.Barrier(6)
    statuses: list[dict] = []
    st_lock = threading.Lock()

    def worker():
        barrier.wait()
        st = reg.status("ios-test-1")
        with st_lock:
            statuses.append(st)

    with patch.object(client, "health", side_effect=slow_health):
        threads = [threading.Thread(target=worker) for _ in range(6)]
        for t in threads:
            t.start()
        assert entered.wait(timeout=2.0)
        release.set()
        for t in threads:
            t.join(timeout=2.0)

    assert calls == 1
    assert len(statuses) == 6
    assert all(s["online"] and s["ble_connected"] and s["ble_name"] == "UMH-COALESCE" for s in statuses)


def test_control_events_emits_control_error_with_udid(monkeypatch):
    from socketio_handlers import control_events

    handlers: dict[str, object] = {}
    emitted: list[tuple[str, dict, dict]] = []

    class FakeSocketIO:
        def on(self, event):
            def deco(fn):
                handlers[event] = fn
                return fn
            return deco

        def emit(self, event, payload, **kwargs):
            emitted.append((event, payload, kwargs))

    control_events.register(FakeSocketIO())
    monkeypatch.setattr("socketio_handlers.reservation_gate", lambda udid: None)
    monkeypatch.setattr(control_events, "_sid", lambda: "sid-123")
    monkeypatch.setattr(
        control_events._svc,
        "touch",
        MagicMock(side_effect=AppError(ErrorCode.INTERNAL_ERROR, "ESP32-HID 蓝牙未连接")),
    )

    touch_handler = handlers["control:touch"]
    touch_handler({"udid": "ios-test-1", "nx": 0.5, "ny": 0.5, "action": 0})

    assert len(emitted) == 1
    ev, payload, kwargs = emitted[0]
    assert ev == "control:error"
    assert ev != "stream:error"
    assert payload["udid"] == "ios-test-1"
    assert "ESP32-HID 蓝牙未连接" in payload["message"]
    assert kwargs.get("room") == "sid-123"


def test_transform_hid_xy_all_orientations():
    from ios.esp32_hid import transform_hid_xy

    assert transform_hid_xy(0.2, 0.3, "portrait") == pytest.approx((0.2, 0.3))
    assert transform_hid_xy(0.2, 0.3, "landscape_right") == pytest.approx((0.7, 0.2))
    assert transform_hid_xy(0.2, 0.3, "landscape_left") == pytest.approx((0.3, 0.8))
    assert transform_hid_xy(0.2, 0.3, "portrait_upside_down") == pytest.approx((0.8, 0.7))
    # Clamp check
    assert transform_hid_xy(-0.5, 1.5, "landscape_right") == pytest.approx((0.0, 0.0))


def test_control_service_auto_rotates_landscape_hid_coords():
    svc = IOSControlService()
    esp32_hid_registry.configure({"IOS_ESP32_HID_MAP": '{"ipad-test":"http://192.0.2.20"}'})
    client = esp32_hid_registry.get_client("ipad-test")
    assert client is not None

    with (
        patch.object(client, "health", return_value={"ok": True, "ble_connected": True}),
        patch.object(client, "tap", return_value={"ok": True}) as mock_tap,
        patch.object(client, "swipe", return_value={"ok": True}) as mock_swipe,
    ):
        res = svc.tap(
            "ipad-test",
            {"nx": 0.2, "ny": 0.8, "video_width": 1600, "video_height": 1200},
            skip_sync=True,
        )
        # Returned JSON stays in logical screen coordinates
        assert res == {"nx": 0.2, "ny": 0.8, "via": "hid"}
        # Sent to ESP32 rotated via landscape_right: (1 - ny, nx) = (0.2, 0.2)
        sent_x, sent_y = mock_tap.call_args.args
        assert sent_x == pytest.approx(0.2)
        assert sent_y == pytest.approx(0.2)

        # Manual override to landscape_left: (ny, 1 - nx)
        esp32_hid_registry.set_orientation("ipad-test", "landscape_left")
        res_sw = svc.swipe(
            "ipad-test",
            {"nx1": 0.8, "ny1": 0.5, "nx2": 0.2, "ny2": 0.5, "duration": 0.25},
            skip_sync=True,
        )
        assert res_sw["nx1"] == 0.8 and res_sw["nx2"] == 0.2
        args = mock_swipe.call_args.args
        assert args[:4] == pytest.approx((0.5, 0.2, 0.5, 0.8))


def test_hid_orientation_api_route(monkeypatch):
    import app as app_mod

    esp32_hid_registry.configure({"IOS_ESP32_HID_MAP": '{"ipad-test":"http://192.0.2.20"}'})
    client_obj = esp32_hid_registry.get_client("ipad-test")
    assert client_obj is not None

    monkeypatch.setattr("services.auth_service.current_user", lambda: {"id": 1, "username": "admin", "role": "super_admin"})
    flask_client = app_mod.app.test_client()

    with patch.object(client_obj, "health", return_value={"ok": True, "ble_connected": True}):
        r = flask_client.post("/api/devices/ipad-test/hid/orientation", json={"orientation": "landscape_left"})
        assert r.status_code == 200
        assert r.get_json()["data"]["orientation"] == "landscape_left"
        assert esp32_hid_registry.get_orientation("ipad-test") == "landscape_left"

        r_bad = flask_client.post("/api/devices/ipad-test/hid/orientation", json={"orientation": "bogus"})
        assert r_bad.status_code == 400

        from services.device_models import MobileDevice
        prev_dev = state.devices.get("ipad-test")
        state.devices["ipad-test"] = MobileDevice(
            udid="ipad-test", platform="ios", source="ios", name="iPad",
            local_wda_port=None, connected=True,
        )
        try:
            r_agent = flask_client.post(
                "/api/v1/agent/devices/ipad-test/hid/orientation",
                json={"orientation": "landscape_right"},
            )
            assert r_agent.status_code == 200
            assert r_agent.get_json()["data"]["orientation"] == "landscape_right"
            assert esp32_hid_registry.get_orientation("ipad-test") == "landscape_right"
        finally:
            if prev_dev is None:
                state.devices.pop("ipad-test", None)
            else:
                state.devices["ipad-test"] = prev_dev


def test_hid_heal_methods_and_routes(monkeypatch):
    import app as app_mod
    from services.device_models import MobileDevice

    svc = IOSControlService()
    esp32_hid_registry.configure({"IOS_ESP32_HID_MAP": '{"ios-heal-1":"http://192.0.2.30"}'})
    client_obj = esp32_hid_registry.get_client("ios-heal-1")
    assert client_obj is not None

    # Client helper payload checks
    fake_resp = MagicMock(status_code=200, content=b'{"ok":true}')
    fake_resp.json.return_value = {"ok": True}
    with patch.object(client_obj._session, "request", return_value=fake_resp) as req:
        client_obj.release_all()
        assert req.call_args.args[:2] == ("POST", "http://192.0.2.30/release-all")
        client_obj.ble_reconnect(delay_ms=1500)
        assert req.call_args.args[:2] == ("POST", "http://192.0.2.30/ble/reconnect")
        assert req.call_args.kwargs["json"] == {"delay_ms": 1500}
        client_obj.reboot()
        assert req.call_args.args[:2] == ("POST", "http://192.0.2.30/reboot")

    fake_adapter = MagicMock()
    prev_dev = state.devices.get("ios-heal-1")
    state.devices["ios-heal-1"] = MobileDevice(
        udid="ios-heal-1", platform="ios", source="ios", name="iPhone",
        local_wda_port=None, connected=True,
    )
    from services.touch_recovery import touch_recovery_service

    pass_retest = {
        "ok": True,
        "changed": True,
        "stale": False,
        "status": "ok",
        "probe": "system_control_center",
        "diff_score": 14.5,
        "changed_pct": 32.0,
        "local_changed_pct": None,
    }
    fail_retest = {
        "ok": False,
        "changed": False,
        "stale": False,
        "status": "heal_retest_failed",
        "probe": "system_control_center",
        "diff_score": 0.0,
        "changed_pct": 0.0,
        "local_changed_pct": None,
    }

    try:
        # Happy path: release_all -> zoom_refresh -> ble_reconnect -> touch_retest
        with (
            patch("services.ios_control_service.get_adapter", return_value=fake_adapter),
            patch("services.ios_control_service.time.sleep"),
            patch.object(touch_recovery_service, "run_touch_retest", return_value=pass_retest) as mock_retest,
            patch.object(client_obj, "health", return_value={
                "ok": True, "ble_connected": True, "ble_encrypted": True,
                "ble_name": "UMH-HEAL", "fw_version": "2.1-heal-ota",
                "sub_touch": 1, "sub_kbd": 1, "sub_consumer": 1,
                "touch_active": False, "tx_count": 42, "last_notify_status": 0, "ble_reconnects": 2,
            }),
            patch.object(client_obj, "release_all", return_value={"ok": True}) as mock_rel,
            patch.object(client_obj, "ble_reconnect", return_value={"ok": True}) as mock_rec,
            patch.object(client_obj, "reboot", return_value={"ok": True}) as mock_rb,
        ):
            res = svc.hid_heal("ios-heal-1", full=True, refresh_zoom=True)
            assert res["ok"] is True
            assert res["hid_ok"] is True
            assert res["ble_ok"] is True
            assert res["touch_verified"] is True
            assert res["status"] == "ok"
            assert res["hid"]["sub_touch"] == 1
            assert res["hid"]["tx_count"] == 42
            mock_rel.assert_called_once()
            mock_rec.assert_called_once_with(delay_ms=1200)
            mock_rb.assert_not_called()
            mock_retest.assert_called_once()
            assert [s["step"] for s in res["steps"]] == ["release_all", "zoom_refresh", "ble_reconnect", "touch_retest"]
            assert fake_adapter.accessibility.call_count == 3

        # No fake ok: BLE reconnects, but touch retest sees unchanged screen -> ok MUST be False
        with (
            patch("services.ios_control_service.get_adapter", return_value=fake_adapter),
            patch("services.ios_control_service.time.sleep"),
            patch.object(touch_recovery_service, "run_touch_retest", return_value=fail_retest),
            patch.object(touch_recovery_service, "write_diagnostic_log"),
            patch.object(client_obj, "health", return_value={"ok": True, "ble_connected": True, "ble_encrypted": True, "ble_name": "UMH-HEAL", "fw_version": "2.1-heal-ota"}),
            patch.object(client_obj, "release_all", return_value={"ok": True}),
            patch.object(client_obj, "ble_reconnect", return_value={"ok": True}),
        ):
            res_fail = svc.hid_heal("ios-heal-1", full=True, refresh_zoom=False)
            assert res_fail["ok"] is False
            assert res_fail["hid_ok"] is True
            assert res_fail["ble_ok"] is True
            assert res_fail["touch_verified"] is False
            assert res_fail["status"] == "heal_retest_failed"

        # Escalation path: ble_reconnect fails -> reboot_fallback runs -> retest passes
        with (
            patch("services.ios_control_service.get_adapter", return_value=fake_adapter),
            patch("services.ios_control_service.time.sleep"),
            patch.object(touch_recovery_service, "run_touch_retest", return_value=pass_retest),
            patch.object(client_obj, "health", return_value={"ok": True, "ble_connected": True, "ble_encrypted": True, "ble_name": "UMH-HEAL", "fw_version": "2.1-heal-ota"}),
            patch.object(client_obj, "release_all", return_value={"ok": True}),
            patch.object(client_obj, "ble_reconnect", side_effect=AppError(ErrorCode.INTERNAL_ERROR, "404")),
            patch.object(client_obj, "reboot", return_value={"ok": True}) as mock_rb2,
        ):
            res2 = svc.hid_heal("ios-heal-1", full=True, refresh_zoom=False)
            assert res2["ok"] is True
            mock_rb2.assert_called_once()
            assert any(s["step"] == "reboot_fallback" and s["ok"] is True for s in res2["steps"])

        # API routes (/api/devices and /api/v1/agent/devices)
        monkeypatch.setattr("services.auth_service.current_user", lambda: {"id": 1, "username": "admin", "role": "super_admin"})
        flask_client = app_mod.app.test_client()
        with patch.object(svc, "hid_heal", return_value={"ok": True, "steps": [], "hid": {"ble_connected": True}}):
            with patch("api.control_api._svc.hid_heal", return_value={"ok": True, "steps": [], "hid": {"ble_connected": True}}) as m1:
                r1 = flask_client.post("/api/devices/ios-heal-1/hid/heal", json={"full": True, "refresh_zoom": True})
                assert r1.status_code == 200
                assert r1.get_json()["data"]["ok"] is True
                m1.assert_called_once_with("ios-heal-1", full=True, refresh_zoom=True, verify_touch=True)
            with patch("api.agent_api.ios_control_service.hid_heal", return_value={"ok": True, "steps": [], "hid": {"ble_connected": True}}) as m2:
                r2 = flask_client.post("/api/v1/agent/devices/ios-heal-1/hid/heal", json={"full": False, "refresh_zoom": False})
                assert r2.status_code == 200
                assert r2.get_json()["data"]["ok"] is True
                m2.assert_called_once_with("ios-heal-1", full=False, refresh_zoom=False, verify_touch=True)
    finally:
        if prev_dev is None:
            state.devices.pop("ios-heal-1", None)
        else:
            state.devices["ios-heal-1"] = prev_dev


def test_hid_api_routes(monkeypatch):
    import app as app_mod

    esp32_hid_registry.configure({"IOS_ESP32_HID_MAP": '{"ios-test-1":"http://192.0.2.10"}'})
    client_obj = esp32_hid_registry.get_client("ios-test-1")
    assert client_obj is not None

    monkeypatch.setattr("services.auth_service.current_user", lambda: {"id": 1, "username": "admin", "role": "super_admin"})
    flask_client = app_mod.app.test_client()

    with (
        patch.object(client_obj, "health", return_value={"ok": True, "ble_connected": True, "fw_version": "1.3-enc-ota", "ble_name": "UMH-TEST", "rssi": -20}),
        patch.object(client_obj, "wake_and_unlock", return_value={"ok": True, "woken": True, "typed_passcode": True}) as mock_unlock,
        patch.object(client_obj, "combo", return_value={"ok": True}) as mock_combo,
    ):
        r = flask_client.get("/api/devices/ios-test-1/hid")
        assert r.status_code == 200
        assert r.get_json()["data"]["active_channel"] == "hid"

        r_mode = flask_client.post("/api/devices/ios-test-1/hid/mode", json={"mode": "wda"})
        assert r_mode.status_code == 200
        assert r_mode.get_json()["data"]["mode"] == "wda"

        r_unlock = flask_client.post("/api/devices/ios-test-1/hid/unlock", json={"passcode": "000000"})
        assert r_unlock.status_code == 200
        mock_unlock.assert_called_once_with("000000")

        r_combo = flask_client.post("/api/devices/ios-test-1/hid/combo", json={"modifiers": ["cmd"], "key": "h", "hold_ms": 50})
        assert r_combo.status_code == 200
        mock_combo.assert_called_once_with(["cmd"], "h", hold_ms=50)
