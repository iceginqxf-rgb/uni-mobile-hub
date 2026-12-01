"""HEVC transport policy, framing, and MJPEG fallback. No device required."""

import time

from ios.device_models import IOSDevice
from ios.screen_transport.base import BaseScreenTransport, EncodedPacket
from services.encoded_stream import EncodedStreamSession
from services.ios_file_service import media_afc_path
from ios.ios_adapter import IOSAdapter
from ios.screen_transport.framing import frame_access_unit
from ios.screen_transport.hevc_rsd import (
    HevcRsdTransport,
    build_rtcp_pli,
    build_rtcp_rr,
    normalize_hid_xy,
)
from ios.screen_transport.policy import hevc_supported_ios, resolve_screen_provider
from services.ios_stream_service import IOSStreamService
from services.runtime_state import state
from utils.app_errors import AppError, ErrorCode


def test_resolve_wda_bundle_prefers_the_installed_runner():
    configured = "com.facebook.WebDriverAgentRunner.crts.test.xctrunner"
    installed = configured + ".xctrunner"
    assert IOSAdapter.resolve_wda_bundle(configured, [installed]) == installed
    assert IOSAdapter.resolve_wda_bundle(configured, [configured]) == configured
    assert IOSAdapter.resolve_wda_bundle(configured, ["com.example.app"]) == configured


def test_media_afc_path_keeps_directory_prefixes():
    assert media_afc_path(".") == "/"
    assert media_afc_path("DCIM/100APPLE") == "/DCIM/100APPLE"
    assert media_afc_path("/DCIM/100APPLE/") == "/DCIM/100APPLE"


def test_hevc_version_gate():
    assert hevc_supported_ios("27.0") is True
    assert hevc_supported_ios("27.0.1") is True
    assert hevc_supported_ios("18.6.2") is False
    assert hevc_supported_ios("26.0.1") is False
    assert hevc_supported_ios("17.4") is False
    assert hevc_supported_ios("16.7") is False
    assert hevc_supported_ios("") is False


def test_resolve_auto_and_explicit():
    assert resolve_screen_provider("auto", "27.0") == "hevc"
    assert resolve_screen_provider("auto", "18.6.2") == "mjpeg"
    assert resolve_screen_provider("hevc", "18.6.2") == "mjpeg"
    assert resolve_screen_provider("screenshot", "18.0") == "screenshot"
    assert resolve_screen_provider(None, "18.0", default="mjpeg") == "mjpeg"
    assert resolve_screen_provider("nope", "18.0") == "mjpeg"


def test_rtcp_feedback_packets_are_well_formed():
    pli = build_rtcp_pli(1, 2)
    rr = build_rtcp_rr(1, 2, 10)
    assert len(pli) == 12
    assert len(rr) == 32 + 12


def test_frame_access_unit_layout():
    nal = b"\x00\x01"
    framed = frame_access_unit([nal], key=True)
    assert framed[4] == 0
    assert int.from_bytes(framed[:4], "big") == 1 + 4 + len(nal)
    assert frame_access_unit([nal], key=False)[4] == 1
    assert frame_access_unit([nal], key=True, reset=True)[4] == 2


class _Jpeg:
    name = "mjpeg"

    def __init__(self):
        self.stopped = False

    @staticmethod
    def start():
        return None

    def stop(self):
        self.stopped = True

    def read_frame(self):
        time.sleep(0.02)
        if self.stopped:
            return None
        return b"\xff\xd8\xff\xd9"

    def health(self):
        return not self.stopped

    @staticmethod
    def get_frame_size():
        return 2, 2


class _Adapter:
    def __init__(self):
        self.jpeg = _Jpeg()
        self.transport_calls = 0

    @staticmethod
    def check_wda(_udid):
        return True

    def connect(self, udid):
        raise AssertionError(f"connect should not run when WDA is up ({udid})")

    def make_screen_transport(self, _udid):
        self.transport_calls += 1
        raise AppError(ErrorCode.SCREEN_PROVIDER_FAILED, "no hevc in this test")

    def make_screen_provider(self, _udid, name, **_kwargs):
        assert name == "mjpeg"
        return self.jpeg

    def fallback_provider(self, _udid, **_kwargs):
        raise AssertionError("hevc failure must fall back to mjpeg, not screenshot")


def test_hevc_open_failure_falls_back_to_mjpeg(monkeypatch):
    udid = "udid-hevc-fallback"
    state.devices[udid] = IOSDevice(
        udid=udid, ios_version="27.0", connected=True, local_wda_port=18100
    )
    adapter = _Adapter()
    monkeypatch.setattr("services.ios_stream_service.get_adapter", lambda: adapter)
    svc = IOSStreamService({"IOS_SCREEN_PROVIDER": "mjpeg", "IOS_STREAM_MAX_RECOVERY": 1})
    try:
        status = svc.start_stream(udid, provider="auto")
        assert adapter.transport_calls == 1
        assert status["provider"] == "mjpeg"
        assert status["running"] is True
    finally:
        svc.stop_stream(udid)
        state.devices.pop(udid, None)
        state.streams.pop(udid, None)


def test_request_keyframe_is_safe_without_a_stream():
    IOSStreamService({}).request_keyframe("missing-device")
    assert True


class _DyingTransport(BaseScreenTransport):
    name = "hevc"

    def __init__(self):
        self.stopped = False

    def start(self) -> None:
        return None

    def stop(self) -> None:
        self.stopped = True

    def read_packet(self):
        return None

    def health(self) -> bool:
        return False

    def request_keyframe(self) -> None:
        return None


def test_unhealthy_hevc_releases_the_tunnel_then_uses_mjpeg(monkeypatch):
    udid = "udid-hevc-release"
    transport = _DyingTransport()
    state.devices[udid] = IOSDevice(
        udid=udid, ios_version="27.0", connected=True, local_wda_port=18100
    )
    state.streams[udid] = EncodedStreamSession(udid, transport)
    adapter = _Adapter()
    monkeypatch.setattr("services.ios_stream_service.get_adapter", lambda: adapter)
    svc = IOSStreamService({"IOS_SCREEN_PROVIDER": "mjpeg", "IOS_STREAM_MAX_RECOVERY": 1})
    try:
        svc._on_unhealthy(udid)
        assert transport.stopped is True
        deadline = time.time() + 4
        while time.time() < deadline:
            current = state.streams.get(udid)
            if current is not None and current.provider_name == "mjpeg":
                break
            time.sleep(0.05)
        assert state.streams[udid].provider_name == "mjpeg"
    finally:
        svc.stop_stream(udid)
        state.devices.pop(udid, None)
        state.streams.pop(udid, None)


def test_full_hevc_queue_drop_asks_for_a_keyframe():
    transport = HevcRsdTransport("udid-queue")
    delta = EncodedPacket(codec="hevc", keyframe=False, data=b"\x00\x00\x00\x01\x01")
    for _ in range(45):
        transport._queue.put_nowait(delta)
    transport._enqueue(EncodedPacket(codec="hevc", keyframe=False, data=b"\x00\x00\x00\x01\x01"))
    assert transport._want_key is True
    assert transport._queue.qsize() == 45

    transport._want_key = False
    transport._enqueue(
        EncodedPacket(
            codec="hevc",
            keyframe=True,
            data=frame_access_unit([b"\x28"], key=True),
        )
    )
    found = None
    while not transport._queue.empty():
        item = transport._queue.get_nowait()
        if item.keyframe:
            found = item
    assert found is not None and found.reset is True and found.data[4] == 2


def test_normalize_hid_xy_bounds_and_clamping():
    assert normalize_hid_xy(0.0, 0.0) == (0, 0)
    assert normalize_hid_xy(1.0, 1.0) == (65535, 65535)
    assert normalize_hid_xy(0.5, 0.5) == (32768, 32768)
    assert normalize_hid_xy(-0.25, 1.5) == (0, 65535)


def test_ios_control_service_touch_uses_hevc_hid_fast_path_and_falls_back(monkeypatch):
    from unittest.mock import MagicMock

    from services.ios_control_service import IOSControlService

    udid = "IOS-HID-TEST-01"
    state.devices[udid] = IOSDevice(udid=udid, ios_version="27.3", connected=True, screen_width=428, screen_height=926)

    sent = []

    class _HidTransport:
        def __init__(self, enabled=True):
            self.enabled = enabled

        def supports_hid_touch(self):
            return self.enabled

        def send_touch(self, nx, ny, action):
            sent.append((round(nx, 4), round(ny, 4), action))
            return True

    adapter = MagicMock()
    ctrl = MagicMock(spec=["get_window_size", "tap"])
    adapter.controller.return_value = ctrl
    monkeypatch.setattr("services.ios_control_service.get_adapter", lambda _u=None: adapter)

    tr = _HidTransport(enabled=True)
    state.streams[udid] = type("_Sess", (), {"transport": tr})()
    try:
        svc = IOSControlService()
        res = svc.touch(udid, {"action": 0, "x": 100, "y": 200, "display_width": 200, "display_height": 400})
        assert res == {"nx": 0.5, "ny": 0.5, "action": 0, "via": "hid"}
        assert sent == [(0.5, 0.5, 0)]
        adapter.controller.assert_not_called()
        ctrl.tap.assert_not_called()
        ctrl.get_window_size.assert_not_called()

        # When HID fast path is unavailable, fall back to WDA controller
        tr.enabled = False
        ctrl.get_window_size.return_value = (428, 926)
        res_fb = svc.touch(udid, {"action": 1, "x": 100, "y": 200, "display_width": 200, "display_height": 400})
        assert res_fb == {"x": 214, "y": 463, "action": 1}
        ctrl.tap.assert_called_once_with(214, 463)
    finally:
        state.devices.pop(udid, None)
        state.streams.pop(udid, None)


def test_hevc_hid_loop_dispatches_contact_and_release(monkeypatch):
    import asyncio
    from unittest.mock import patch

    from pymobiledevice3.remote.core_device.hid_service import (
        DIGITIZER_SURFACE_MAIN_TOUCHSCREEN,
        TOUCHSCREEN_STATE_CONTACT,
        TOUCHSCREEN_STATE_RELEASE,
    )

    transport = HevcRsdTransport("IOS-HID-LOOP")
    calls = []

    class _FakeUhs:
        def __init__(self, _rsd):
            self.entered = False
            self.exited = False

        async def __aenter__(self):
            self.entered = True
            return self

        async def __aexit__(self, *args):
            self.exited = True

        async def send_touchscreen(self, st, x, y, service_id=DIGITIZER_SURFACE_MAIN_TOUCHSCREEN):
            calls.append((st, x, y, service_id))

    async def _run_test():
        transport._stream_started_at = time.monotonic() - 1.0  # skip initial 0.3s settle sleep
        transport._hid_queue = asyncio.Queue(maxsize=64)
        await transport._hid_queue.put((0, 32768, 16384))
        await transport._hid_queue.put((2, 40000, 16384))
        await transport._hid_queue.put((1, 40000, 16384))
        task = asyncio.create_task(transport._hid_loop(object()))
        while not transport._hid_queue.empty():
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.02)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    with patch("pymobiledevice3.remote.core_device.hid_service.UniversalHIDServiceService", _FakeUhs):
        asyncio.run(_run_test())

    assert calls == [
        (TOUCHSCREEN_STATE_CONTACT, 32768, 16384, DIGITIZER_SURFACE_MAIN_TOUCHSCREEN),
        (TOUCHSCREEN_STATE_CONTACT, 40000, 16384, DIGITIZER_SURFACE_MAIN_TOUCHSCREEN),
        (TOUCHSCREEN_STATE_RELEASE, 40000, 16384, DIGITIZER_SURFACE_MAIN_TOUCHSCREEN),
    ]


def test_resolve_screen_provider_with_avfoundation():
    assert resolve_screen_provider("auto", "27.0", avfoundation_enabled=True) == "hevc"
    assert resolve_screen_provider("auto", "15.8.7", avfoundation_enabled=True) == "avfoundation"
    assert resolve_screen_provider("hevc", "18.6.2", avfoundation_enabled=True) == "avfoundation"
    assert resolve_screen_provider("avfoundation", "15.8.7", avfoundation_enabled=False) == "mjpeg"
    assert resolve_screen_provider("avfoundation", "15.8.7", avfoundation_enabled=True) == "avfoundation"


def test_frame_avcc_access_unit_layout():
    from ios.screen_transport.avfoundation_macos import frame_avcc_access_unit

    au = b"\x00\x00\x00\x02\x65\x88"
    key = frame_avcc_access_unit(au, key=True)
    assert key[4] == 0
    assert int.from_bytes(key[:4], "big") == 1 + len(au)
    assert key[5:] == au
    assert frame_avcc_access_unit(au, key=False)[4] == 1
    assert frame_avcc_access_unit(au, key=True, reset=True)[4] == 2


def test_avfoundation_transport_wire_protocol_and_rotation():
    import socket
    import struct
    import threading
    from ios.screen_transport.avfoundation_macos import (
        MSG_CONFIG,
        MSG_DELTA,
        MSG_KEY,
        MSG_KEY_RESET,
        AvFoundationTransport,
    )

    received_cmds = bytearray()

    def _pack(msg_type: int, payload: bytes) -> bytes:
        return struct.pack("!BI", msg_type, len(payload)) + payload

    def _cfg_payload(codec: str, avcc: bytes) -> bytes:
        c = codec.encode("ascii")
        return struct.pack("!H", len(c)) + c + avcc

    def _fake_launch(port: int, token: str) -> None:
        def _worker():
            with socket.create_connection(("127.0.0.1", port), timeout=5) as s:
                s.sendall((token + "\n").encode("ascii"))
                avcc1 = b"\x01\x64\x00\x2a\xff"
                s.sendall(_pack(MSG_CONFIG, _cfg_payload("avc1.64002a", avcc1)))
                s.sendall(_pack(MSG_KEY_RESET, b"\x00\x00\x00\x02\x65\x01"))
                s.sendall(_pack(MSG_DELTA, b"\x00\x00\x00\x02\x41\x02"))
                # Wait briefly for request_keyframe 'K' before sending rotated config
                s.settimeout(1.0)
                try:
                    data = s.recv(16)
                    received_cmds.extend(data)
                except OSError:
                    pass
                avcc2 = b"\x01\x64\x00\x2a\xfe"
                s.sendall(_pack(MSG_CONFIG, _cfg_payload("avc1.64002a", avcc2)))
                s.sendall(_pack(MSG_KEY_RESET, b"\x00\x00\x00\x02\x65\x03"))
                # Keep socket open until client stops
                while True:
                    try:
                        more = s.recv(64)
                        if not more:
                            break
                        received_cmds.extend(more)
                    except OSError:
                        break

        threading.Thread(target=_worker, daemon=True).start()

    tr = AvFoundationTransport("IOS-AVF-01", "TestPhone", _launch_fn=_fake_launch)
    tr.start()
    try:
        assert tr.health() is True
        assert tr.supports_hid_touch() is False

        p1 = tr.read_packet()
        assert p1 is not None and p1.codec == "h264" and p1.keyframe is True and p1.reset is True
        assert p1.codec_string == "avc1.64002a" and p1.description == b"\x01\x64\x00\x2a\xff"

        p2 = tr.read_packet()
        assert p2 is not None and p2.keyframe is False and p2.reset is False

        tr.request_keyframe()
        p3 = tr.read_packet()
        assert p3 is not None and p3.keyframe is True and p3.reset is True
        assert p3.description == b"\x01\x64\x00\x2a\xfe"
        assert b"K" in bytes(received_cmds)
    finally:
        tr.stop()
        assert tr.health() is False


def test_encoded_stream_session_emits_hid_touch_and_reconfig_on_rotation(monkeypatch):
    import base64

    emitted = []
    monkeypatch.setattr("services.encoded_stream._emit_safe", lambda ev, payload, room=None: emitted.append((ev, payload)))

    class _FakeTransport(BaseScreenTransport):
        name = "avfoundation"

        def __init__(self):
            self._packets = [
                EncodedPacket(codec="h264", keyframe=True, data=b"k1", codec_string="avc1.64002a", description=b"cfg1", reset=True),
                EncodedPacket(codec="h264", keyframe=False, data=b"d1", codec_string="avc1.64002a", description=b"cfg1"),
                EncodedPacket(codec="h264", keyframe=True, data=b"k2", codec_string="avc1.64002a", description=b"cfg2", reset=True),
            ]
            self.stopped = False

        @staticmethod
        def supports_hid_touch():
            return False

        def start(self):
            return None

        def stop(self):
            self.stopped = True

        def read_packet(self):
            if self._packets:
                return self._packets.pop(0)
            self.stopped = True
            return None

        def health(self):
            return not self.stopped

    sess = EncodedStreamSession("IOS-ROT-01", _FakeTransport())
    sess.start()
    deadline = time.time() + 3.0
    while time.time() < deadline:
        if any(ev == "stream:error" for ev, _ in emitted):
            break
        time.sleep(0.02)
    sess.stop()

    started = [p for ev, p in emitted if ev == "stream:started"]
    configs = [p for ev, p in emitted if ev == "stream:hevc-config"]
    frames = [p for ev, p in emitted if ev == "stream:hevc"]
    assert started == [{"udid": "IOS-ROT-01", "provider": "avfoundation", "hid_touch": False}]
    assert [base64.b64decode(c["description"]) for c in configs] == [b"cfg1", b"cfg2"]
    assert len(frames) == 3


def test_avfoundation_open_failure_and_unhealthy_fall_back_to_mjpeg(monkeypatch):
    udid = "udid-avf-fallback"
    state.devices[udid] = IOSDevice(
        udid=udid, ios_version="15.8.7", connected=True, local_wda_port=18100
    )

    class _AvfFailAdapter:
        def __init__(self):
            self.jpeg = _Jpeg()
            self.calls = []

        @staticmethod
        def check_wda(_udid):
            return True

        def make_screen_transport(self, _udid, provider="hevc"):
            self.calls.append(provider)
            raise AppError(ErrorCode.SCREEN_PROVIDER_FAILED, "avf failed")

        def make_screen_provider(self, _udid, name, **_kwargs):
            assert name == "mjpeg"
            return self.jpeg

    adapter = _AvfFailAdapter()
    monkeypatch.setattr("services.ios_stream_service.get_adapter", lambda: adapter)
    monkeypatch.setattr("ios.screen_transport.avfoundation_macos.avfoundation_api_available", lambda: True)
    svc = IOSStreamService(
        {"IOS_SCREEN_PROVIDER": "mjpeg", "IOS_ENABLE_AVFOUNDATION": "1", "IOS_STREAM_MAX_RECOVERY": 1}
    )
    try:
        status = svc.start_stream(udid, provider="auto")
        assert adapter.calls == ["avfoundation"]
        assert status["provider"] == "mjpeg"
        assert status["running"] is True
    finally:
        svc.stop_stream(udid)
        state.devices.pop(udid, None)
        state.streams.pop(udid, None)


def test_start_stream_reattaches_wda_only_for_avfoundation(monkeypatch):
    udid_avf = "udid-avf-reattach"
    udid_hevc = "udid-hevc-no-reattach"
    state.devices[udid_avf] = IOSDevice(
        udid=udid_avf, ios_version="15.8.7", connected=True, local_wda_port=18100
    )
    state.devices[udid_hevc] = IOSDevice(
        udid=udid_hevc, ios_version="27.0", connected=True, local_wda_port=18101
    )

    class _OkTransport(BaseScreenTransport):
        def __init__(self, prov_name):
            self.name = prov_name
            self.stopped = False

        def start(self):
            return None

        def stop(self):
            self.stopped = True

        def read_packet(self):
            if self.stopped:
                return None
            time.sleep(0.05)
            return EncodedPacket(
                codec="h264" if self.name == "avfoundation" else "hevc",
                keyframe=True,
                data=b"\x00\x00\x00\x02\x00\x01",
                codec_string="avc1.64002a" if self.name == "avfoundation" else "hev1.1.6.L150.B0",
                description=b"\x01\x02",
                reset=True,
            )

        def health(self):
            return not self.stopped

    class _RecordingAdapter:
        def __init__(self):
            self.reattach_calls = []

        @staticmethod
        def check_wda(_udid):
            return True

        def make_screen_transport(self, _udid, provider="hevc"):
            return _OkTransport(provider)

        @staticmethod
        def make_screen_provider(_udid, _name, **_kwargs):
            return _Jpeg()

        def reconnect_wda_after_usb_switch(self, udid):
            self.reattach_calls.append(udid)

    adapter = _RecordingAdapter()
    monkeypatch.setattr("services.ios_stream_service.get_adapter", lambda: adapter)
    monkeypatch.setattr("ios.screen_transport.avfoundation_macos.avfoundation_api_available", lambda: True)
    svc = IOSStreamService(
        {"IOS_SCREEN_PROVIDER": "mjpeg", "IOS_ENABLE_AVFOUNDATION": "1", "IOS_STREAM_MAX_RECOVERY": 1}
    )
    try:
        st_avf = svc.start_stream(udid_avf, provider="auto")
        assert st_avf["provider"] == "avfoundation"
        assert adapter.reattach_calls == [udid_avf]

        st_hevc = svc.start_stream(udid_hevc, provider="auto")
        assert st_hevc["provider"] == "hevc"
        assert adapter.reattach_calls == [udid_avf]

        st_mjpeg = svc.start_stream(udid_avf, provider="mjpeg")
        assert st_mjpeg["provider"] == "mjpeg"
        assert adapter.reattach_calls == [udid_avf]
    finally:
        svc.stop_stream(udid_avf)
        svc.stop_stream(udid_hevc)
        state.devices.pop(udid_avf, None)
        state.devices.pop(udid_hevc, None)
        state.streams.pop(udid_avf, None)
        state.streams.pop(udid_hevc, None)


def test_ios_adapter_make_screen_transport_passes_sibling_exclude_names():
    udid_target = "IOS-TARGET-IPAD"
    udid_other = "IOS-OTHER-IPHONE"
    state.devices[udid_target] = IOSDevice(
        udid=udid_target, name="DeviceA", ios_version="15.8.8", connected=True, local_wda_port=18100
    )
    state.devices[udid_other] = IOSDevice(
        udid=udid_other, name="DeviceB", ios_version="15.8.7", connected=True, local_wda_port=18101
    )
    try:
        adapter = IOSAdapter({})
        tr = adapter.make_screen_transport(udid_target, provider="avfoundation")
        assert tr.device_name == "DeviceA"
        assert tr.exclude_names == ["DeviceB"]
    finally:
        state.devices.pop(udid_target, None)
        state.devices.pop(udid_other, None)
