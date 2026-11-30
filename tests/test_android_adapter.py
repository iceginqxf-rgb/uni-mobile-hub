"""Unit tests for local AndroidAdapter, AdbClient, AndroidController, and service routing."""

from __future__ import annotations

import io
import os
import subprocess
from types import SimpleNamespace

import pytest
from PIL import Image

from android.adb_client import AdbClient
from android.android_adapter import AndroidAdapter
from services import get_adapter, init_platform
from services.device_info import collect as collect_device_info
from services.ios_app_service import IOSAppService
from services.ios_control_service import IOSControlService
from services.ios_file_service import IOSFileService
from services.runtime_state import state
from utils.app_errors import AppError


@pytest.fixture(autouse=True)
def _clean_state():
    state.devices.clear()
    state.controllers.clear()
    state.streams.clear()
    state.viewers.clear()
    state.last_activity.clear()
    yield
    state.devices.clear()
    state.controllers.clear()
    state.streams.clear()
    state.viewers.clear()
    state.last_activity.clear()


def _fake_png() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (120, 240), (10, 80, 200)).save(buf, format="PNG")
    return buf.getvalue()


def test_android_adapter_discover_connect_control_and_services(monkeypatch, tmp_path):
    calls: list[list[str]] = []
    png_bytes = _fake_png()

    def fake_run(cmd, capture_output=True, text=True, timeout=15):
        adb_args = cmd[1:]
        calls.append(adb_args)
        joined = " ".join(adb_args)
        if adb_args == ["devices", "-l"]:
            return subprocess.CompletedProcess(
                cmd,
                0,
                "List of devices attached\nand-001 device usb:1-1 product:lmi model:Redmi_K30_Pro transport_id:6\n",
                "",
            )
        if "getprop ro.product.marketname" in joined:
            return subprocess.CompletedProcess(
                cmd,
                0,
                "Redmi K30 Pro\n---\n\n---\nRedmi K30 Pro\n---\n16\n---\nPhysical size: 1080x2400\n---\ncom.bytedance.android.doubaoime/.ImeService\n",
                "",
            )
        if "dumpsys input" in joined:
            return subprocess.CompletedProcess(cmd, 0, "SurfaceOrientation: 0\n", "")
        if "exec-out" in joined and "screencap" in joined:
            return subprocess.CompletedProcess(cmd, 0, png_bytes, "")
        if "pm list packages" in joined:
            return subprocess.CompletedProcess(cmd, 0, "package:com.tencent.mm\npackage:com.example.demo\n", "")
        if "install" in adb_args:
            return subprocess.CompletedProcess(cmd, 0, "Success\n", "")
        if "uninstall" in adb_args:
            return subprocess.CompletedProcess(cmd, 0, "Success\n", "")
        if "ls" in joined or "[ -d" in joined:
            return subprocess.CompletedProcess(cmd, 0, "D|/sdcard/Download\nF|/sdcard/notes.txt\n", "")
        if "pull" in adb_args:
            dst_local = adb_args[-1]
            with open(dst_local, "wb") as fh:
                fh.write(b"hello-android")
            return subprocess.CompletedProcess(cmd, 0, "1 file pulled", "")
        if "push" in adb_args:
            return subprocess.CompletedProcess(cmd, 0, "1 file pushed", "")
        if "dumpsys battery" in joined:
            return subprocess.CompletedProcess(cmd, 0, "Qualcomm\n---\narm64-v8a\n---\n16.0\n---\nlevel: 85\nstatus: 2\n", "")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr("android.adb_client.shutil.which", lambda name: "/usr/local/bin/adb" if name == "adb" else None)
    monkeypatch.setattr("android.adb_client.subprocess.run", fake_run)

    reg = init_platform({"IOS_ENABLED": "0", "ANDROID_ENABLED": "1"})
    devices = reg.discover()
    assert len(devices) == 1
    dev = devices[0]
    assert dev.udid == "and-001"
    assert dev.platform == "android"
    assert dev.name == "Redmi K30 Pro"
    assert dev.screen_width == 1080
    assert dev.screen_height == 2400

    connected = reg.connect("and-001")
    assert connected.connected is True

    svc = IOSControlService()
    res = svc.tap("and-001", {"x": 54, "y": 120, "display_width": 108, "display_height": 240})
    assert res == {"x": 540, "y": 1200}
    svc.button("and-001", "back")
    svc.key("and-001", "recent")
    # Unicode without ADBKeyBoard falls back to clipboard + paste keyevent 279.
    svc.input_text("and-001", {"text": "你好世界"})
    assert any("cmd clipboard set-text" in " ".join(c) for c in calls)
    assert any("input keyevent 279" in " ".join(c) for c in calls)

    shot = svc.screenshot("and-001", as_base64=False)
    assert shot["bytes"][:2] == b"\xff\xd8"

    apps = IOSAppService.list_apps("and-001")
    assert [a["bundle_id"] for a in apps["apps"]] == ["com.example.demo", "com.tencent.mm"]
    assert IOSAppService.install("and-001", "/tmp/demo.apk")["installed"] is True
    assert IOSAppService.uninstall("and-001", "com.example.demo")["uninstalled"] is True

    tree = IOSFileService.tree("and-001", ".")
    assert tree["entries"][0]["isDir"] is True
    pulled = IOSFileService.pull_to_temp("and-001", "/sdcard/notes.txt")
    assert open(pulled, "rb").read() == b"hello-android"
    os.remove(pulled)

    info = collect_device_info("and-001")
    assert info["platform"] == "android"
    assert info["battery"] == {"level": 85, "charging": True}

    reg.disconnect("and-001")
    assert state.get_device("and-001").connected is False


def test_android_adapter_degrades_when_adb_missing(monkeypatch):
    monkeypatch.setattr("android.adb_client.shutil.which", lambda _name: None)
    adapter = AndroidAdapter({"ANDROID_ADB_BIN": ""})
    assert adapter.is_backend_available() is False
    assert adapter.discover() == []
    with pytest.raises(AppError):
        adapter.adb.shell("x", "echo hi")


def test_android_connect_does_not_trip_idle_reaper_mid_connect(monkeypatch):
    from android.device_models import AndroidDevice
    from services.idle_reaper import IdleReaper

    monkeypatch.setattr("android.adb_client.shutil.which", lambda name: "/usr/bin/adb" if name == "adb" else None)
    adapter = AndroidAdapter({"ANDROID_USE_SCRCPY": "1"})
    monkeypatch.setattr(adapter.adb, "get_screen_size", lambda _s: (1080, 2400))
    monkeypatch.setattr(adapter.adb, "get_orientation", lambda _s: "PORTRAIT")
    dev = state.upsert_device(AndroidDevice(udid="and-race", name="Phone"))

    reaper = IdleReaper(timeout_s=300)
    reaped_mid_connect = []

    def slow_scrcpy(udid, target_dev, ctrl):
        assert target_dev.connected is False
        assert state.idle_seconds(udid) < 5.0
        reaper._tick(adapter)
        reaped_mid_connect.append(target_dev.connected)
        return None

    monkeypatch.setattr(adapter, "_ensure_scrcpy_session", slow_scrcpy)
    adapter.connect("and-race")
    assert reaped_mid_connect == [False]
    assert dev.connected is True
    assert state.idle_seconds("and-race") < 5.0
    reaper._tick(adapter)
    assert dev.connected is True


def test_webrtc_dispatch_touch_and_scroll_scale_to_scrcpy_resolution(monkeypatch):
    from android.device_models import AndroidDevice
    from services.webrtc_bridge import WebRTCBridge

    monkeypatch.setattr("android.adb_client.shutil.which", lambda name: "/usr/bin/adb" if name == "adb" else None)
    reg = init_platform({"IOS_ENABLED": "0", "ANDROID_ENABLED": "1"})
    adapter = reg.get("android")
    state.upsert_device(
        AndroidDevice(udid="and-touch", name="Phone", screen_width=1080, screen_height=2400, connected=True)
    )
    ctrl = adapter.controller("and-touch")

    events: list[tuple] = []

    class _FakeScrcpyCtrl:
        def touch(self, x, y, action=0):
            events.append(("touch", x, y, action))

        def swipe(self, x1, y1, x2, y2, duration_ms=200):
            events.append(("swipe", x1, y1, x2, y2, duration_ms))

        def scroll(self, x, y, h_delta, v_delta):
            events.append(("scroll", x, y, h_delta, v_delta))

    fake_session = SimpleNamespace(alive=True, resolution=(486, 1080), control=_FakeScrcpyCtrl())
    ctrl.attach_scrcpy(fake_session)

    # Browser display coordinates (halfway at display 270x600) map to physical 540x1200 -> scrcpy 243x540
    WebRTCBridge._dispatch_control(
        "and-touch",
        {"type": "touch", "action": 0, "x": 135, "y": 300, "display_width": 270, "display_height": 600},
    )
    WebRTCBridge._dispatch_control(
        "and-touch",
        {"type": "touch", "action": 2, "x": 135, "y": 200, "display_width": 270, "display_height": 600},
    )
    WebRTCBridge._dispatch_control(
        "and-touch",
        {"type": "touch", "action": 1, "x": 135, "y": 200, "display_width": 270, "display_height": 600},
    )
    WebRTCBridge._dispatch_control(
        "and-touch",
        {"type": "scroll", "x": 135, "y": 300, "display_width": 270, "display_height": 600, "h": 0, "v": -3},
    )
    ctrl.tap(540, 1200)

    assert events[0] == ("touch", 243, 540, 0)
    assert events[1] == ("touch", 243, 360, 2)
    assert events[2] == ("touch", 243, 360, 1)
    assert events[3] == ("scroll", 243, 540, 0.0, -900.0)
    assert events[4] == ("touch", 243, 540, 0)
    assert events[5] == ("touch", 243, 540, 1)


def test_adb_client_collect_info_full_and_degraded(monkeypatch):
    from android.adb_client import AdbClient

    monkeypatch.setattr("android.adb_client.shutil.which", lambda name: "/usr/bin/adb" if name == "adb" else None)
    adb = AdbClient()
    monkeypatch.setattr(
        adb,
        "_read_meta",
        lambda _s: {
            "name": "Test Android Phone",
            "model": "TEST-M1",
            "os_version": "16",
            "width": 1080,
            "height": 2400,
            "has_adbkeyboard": True,
        },
    )
    monkeypatch.setattr(adb, "get_screen_size", lambda _s: (1080, 2400))

    sample = "\n===FIELD===\n".join(
        [
            "TestVendor",
            "arm64-v8a",
            "BUILD.2026.01",
            "36",
            "Physical density: 440",
            "SOC-9000|platform0|hw0",
            "devcode|board0",
            "ANDROID-TEST-SER01",
            "zh-CN|en-US",
            "Asia/Shanghai",
            "  status: 5\n  level: 88\n  temperature: 325",
            "/dev/block/dm-0 100000000 35000000 65000000 35% /data",
            "MemTotal:        8000000 kB\nMemAvailable:    3000000 kB",
            "    inet 192.0.2.42/24 brd 192.0.2.255 scope global wlan0",
            'Wifi is connected to "LabWiFi"\nWifiInfo: SSID: "LabWiFi", MAC: 02:11:22:33:44:55, IP: /192.0.2.42',
            "",
        ]
    )
    monkeypatch.setattr(adb, "shell", lambda _s, _cmd, timeout=6: sample)
    info = adb.collect_info("ANDROID-TEST-01")

    assert info["battery"] == {"level": 88, "charging": True, "temp_c": 32.5}
    assert info["storage"] == {"used": 35_000_000 * 1024, "total": 100_000_000 * 1024}
    assert info["memory"] == {"used": 5_000_000 * 1024, "total": 8_000_000 * 1024}
    assert info["density_dpi"] == 440
    assert info["cpu_arch"] == "API 36 · arm64-v8a"
    assert info["soc"] == "SOC-9000"
    assert info["model_number"] == "TEST-M1"
    assert info["hardware_model"] == "devcode"
    assert info["serial"] == "ANDROID-TEST-SER01"
    assert info["region"] == "zh-CN"
    assert info["timezone"] == "Asia/Shanghai"
    assert info["ip_address"] == "192.0.2.42"
    assert info["wifi_ssid"] == "LabWiFi"
    assert info["wifi_mac"] == "02:11:22:33:44:55"

    # Degraded empty shell output still returns core device info without crashing
    monkeypatch.setattr(adb, "shell", lambda _s, _cmd, timeout=6: "")
    minimal = adb.collect_info("ANDROID-TEST-01")
    assert minimal["udid"] == "ANDROID-TEST-01"
    assert minimal["resolution"] == {"w": 1080, "h": 2400}
    assert "storage" not in minimal
    assert "memory" not in minimal
    assert "battery" not in minimal
