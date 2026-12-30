"""Tests for Agent Bearer Token auth and unified /api/v1/agent/* endpoints."""

from __future__ import annotations

import base64
import unittest
from unittest.mock import MagicMock, patch

from flask import Flask

from api.agent_api import bp as agent_bp
from app import create_app
from services.device_models import MobileDevice
from services.ios_control_service import ios_control_service
from services.runtime_state import state
from services.screen_guard import screen_guard


class _FakeAdapter:
    platform = "multi"

    def __init__(self, controllers: dict):
        self._controllers = controllers
        self.connect_calls = []

    def discover(self):
        return list(state.devices.values())

    def adapter_for(self, udid: str):
        return self

    def controller(self, udid: str):
        return self._controllers[udid]

    def connect(self, udid: str):
        self.connect_calls.append(udid)
        dev = state.get_device(udid)
        if dev:
            dev.connected = True
        return dev

    def list_apps(self, udid: str, system: bool = False):
        return {"apps": [{"bundle_id": "com.example.demo", "name": "Demo"}], "system": system}


class TestAgentApi(unittest.TestCase):
    def setUp(self):
        self._prev_devices = dict(state.devices)
        self._prev_guard_ocr = screen_guard.get_ocr_fn()
        screen_guard.set_ocr_fn(lambda _b, **_kw: {"items": [], "full_text": "", "count": 0})
        state.devices.clear()
        self.and_udid = "AND-PIXEL-1"
        self.ios_udid = "IOS-PHONE-1"

        state.devices[self.and_udid] = MobileDevice(
            udid=self.and_udid, platform="android", source="adb",
            name="Pixel", screen_width=1000, screen_height=2000, connected=False,
        )
        state.devices[self.ios_udid] = MobileDevice(
            udid=self.ios_udid, platform="ios", source="ios",
            name="iPhone", screen_width=390, screen_height=844, connected=True,
        )

        # Tiny valid 1x1 PNG so PIL/to_jpeg works if needed, or mock screenshot bytes
        self.c_and = MagicMock()
        self.c_ios = MagicMock()
        self.c_and.screenshot.return_value = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4z8AAAAMBAQDJ/pLvAAAAAElFTkSuQmCC"
        )
        self.fake = _FakeAdapter({self.and_udid: self.c_and, self.ios_udid: self.c_ios})

    def tearDown(self):
        screen_guard.set_ocr_fn(self._prev_guard_ocr)
        state.devices.clear()
        state.devices.update(self._prev_devices)

    def test_bearer_token_auth_gate(self):
        app, _ = create_app()
        app.config["AGENT_API_TOKEN"] = "secret-agent-tok"
        state.devices[self.and_udid] = MobileDevice(
            udid=self.and_udid, platform="android", source="adb",
            name="Pixel", screen_width=1000, screen_height=2000, connected=True,
        )

        with patch("api.agent_api.get_adapter", return_value=self.fake):
            with app.test_client() as client:
                # Missing auth -> 401
                self.assertEqual(client.get("/api/v1/agent/devices").status_code, 401)
                # Wrong token -> 401
                self.assertEqual(
                    client.get("/api/v1/agent/devices", headers={"Authorization": "Bearer wrong"}).status_code,
                    401,
                )
                # Valid Bearer -> 200
                r = client.get("/api/v1/agent/devices", headers={"Authorization": "Bearer secret-agent-tok"})
                self.assertEqual(r.status_code, 200)
                self.assertEqual(r.get_json()["data"]["devices"][0]["udid"], self.and_udid)
                # Valid X-Agent-Token -> 200
                r2 = client.get("/api/v1/agent/devices", headers={"X-Agent-Token": "secret-agent-tok"})
                self.assertEqual(r2.status_code, 200)
                self.assertIn("devices", r2.get_json()["data"])

                # Empty token disables static token auth
                app.config["AGENT_API_TOKEN"] = ""
                self.assertEqual(
                    client.get("/api/v1/agent/devices", headers={"Authorization": "Bearer secret-agent-tok"}).status_code,
                    401,
                )

    def test_agent_endpoints_auto_connect_screenshot_normalized_coords_and_apps(self):
        app = Flask(__name__)
        app.register_blueprint(agent_bp)
        token_user = {"id": 0, "username": "agent-api", "role": "admin", "is_active": 1}

        with (
            patch("services.auth_service.current_user", return_value=token_user),
            patch("api.agent_api.get_adapter", return_value=self.fake),
            patch("services.ios_app_service.get_adapter", return_value=self.fake),
            patch("services.ios_control_service.get_adapter", return_value=self.fake),
        ):
            with app.test_client() as client:
                # Auto-connect triggers on first tap against disconnected Android device
                r = client.post(f"/api/v1/agent/devices/{self.and_udid}/tap", json={"nx": 0.5, "ny": 0.25})
                self.assertEqual(r.status_code, 200, r.get_json())
                self.assertIn(self.and_udid, self.fake.connect_calls)
                self.c_and.tap.assert_called_once_with(500, 500)

                # Normalized swipe + longpress
                r = client.post(
                    f"/api/v1/agent/devices/{self.ios_udid}/swipe",
                    json={"nx1": 0.5, "ny1": 0.8, "nx2": 0.5, "ny2": 0.2, "duration": 0.4},
                )
                self.assertEqual(r.status_code, 200)
                self.c_ios.swipe.assert_called_once_with(195, 675, 195, 169, 0.4)

                r = client.post(
                    f"/api/v1/agent/devices/{self.ios_udid}/longpress",
                    json={"nx": 0.5, "ny": 0.5, "duration": 1.0},
                )
                self.assertEqual(r.status_code, 200)
                self.c_ios.long_press.assert_called_once_with(195, 422, 1.0)

                # Raw JPEG screenshot
                r = client.get(f"/api/v1/agent/devices/{self.and_udid}/screenshot")
                self.assertEqual(r.status_code, 200)
                self.assertEqual(r.mimetype, "image/jpeg")
                self.assertEqual(r.data[:2], b"\xff\xd8")
                self.assertEqual(r.headers.get("X-Device-Width"), "1000")

                # JSON screenshot
                r = client.get(f"/api/v1/agent/devices/{self.and_udid}/screenshot?format=json")
                self.assertEqual(r.status_code, 200)
                self.assertIn("data:image/jpeg;base64,", r.get_json()["data"]["image"])

                # Text + enter
                r = client.post(f"/api/v1/agent/devices/{self.and_udid}/text", json={"text": "hi", "enter": True})
                self.assertEqual(r.status_code, 200)
                self.c_and.input_text.assert_any_call("hi")
                self.c_and.input_text.assert_any_call("\n")

                # Key / button dispatch
                r = client.post(f"/api/v1/agent/devices/{self.and_udid}/key", json={"name": "home"})
                self.assertEqual(r.status_code, 200)
                self.c_and.home.assert_called_once()

                # Apps + open/close app
                r = client.get(f"/api/v1/agent/devices/{self.and_udid}/apps")
                self.assertEqual(r.status_code, 200)
                self.assertEqual(r.get_json()["data"]["apps"][0]["bundle_id"], "com.example.demo")

                r = client.post(f"/api/v1/agent/devices/{self.and_udid}/open_app", json={"app": "com.example.demo"})
                self.assertEqual(r.status_code, 200)
                self.c_and.launch_app.assert_called_once_with("com.example.demo")

                r = client.post(f"/api/v1/agent/devices/{self.and_udid}/close_app", json={"app": "com.example.demo"})
                self.assertEqual(r.status_code, 200)
                self.c_and.terminate_app.assert_called_once_with("com.example.demo")

    def test_stream_latest_jpeg_and_fallback_and_agent_hid_routes(self):
        from ios.esp32_hid import esp32_hid_registry
        from services.stream_bridge import StreamSession

        # 1. StreamSession.latest_jpeg() fresh vs stale
        sess = StreamSession(self.ios_udid, MagicMock())
        fake_jpeg = b"\xff\xd8\xff\xe0TESTJPEG"
        self.assertIsNone(sess.latest_jpeg())
        sess._latest_jpeg = fake_jpeg
        sess._latest_ts = 1e9  # monotonic-safe check via patch below
        with patch("services.stream_bridge.time.monotonic", return_value=100.0):
            sess._latest_ts = 98.0
            self.assertEqual(sess.latest_jpeg(max_age=5.0), fake_jpeg)
            sess._latest_ts = 90.0
            self.assertIsNone(sess.latest_jpeg(max_age=5.0))

        # 2. IOSControlService.screenshot prefer_stream + fallback on WDA error
        prev_streams = dict(state.streams)
        state.streams[self.ios_udid] = sess
        try:
            with patch("services.stream_bridge.time.monotonic", return_value=100.0):
                sess._latest_ts = 99.0
                shot = ios_control_service.screenshot(self.ios_udid, as_base64=False, prefer_stream=True)
                self.assertEqual(shot["source"], "stream")
                self.assertEqual(shot["bytes"], fake_jpeg)

                broken_ctrl = MagicMock()
                broken_ctrl.screenshot.side_effect = RuntimeError("WDA frozen")
                broken_adapter = MagicMock()
                broken_adapter.controller.return_value = broken_ctrl
                with patch("services.ios_control_service.get_adapter", return_value=broken_adapter):
                    shot_fb = ios_control_service.screenshot(self.ios_udid, as_base64=False)
                    self.assertEqual(shot_fb["source"], "stream")
                    self.assertEqual(shot_fb["bytes"], fake_jpeg)

            # 3. Agent /status, /hid, /hid/mode, /hid/unlock, /hid/combo, and HID tap when dev.connected=False
            state.devices[self.ios_udid].connected = False
            esp32_hid_registry.configure({"IOS_ESP32_HID_MAP": f'{{"{self.ios_udid}":"http://192.0.2.10"}}'})
            hid_client = esp32_hid_registry.get_client(self.ios_udid)
            assert hid_client is not None

            app = Flask(__name__)
            app.register_blueprint(agent_bp)
            token_user = {"id": 0, "username": "agent-api", "role": "admin", "is_active": 1}

            with (
                patch("services.auth_service.current_user", return_value=token_user),
                patch("api.agent_api.get_adapter", return_value=self.fake),
                patch("services.stream_bridge.time.monotonic", return_value=100.0),
                patch.object(hid_client, "health", return_value={"ok": True, "ble_connected": True, "ble_encrypted": True, "ble_name": "UMH-TEST", "fw_version": "1.3-enc-ota", "rssi": -22}),
                patch.object(hid_client, "tap", return_value={"ok": True}) as mock_tap,
                patch.object(hid_client, "wake_and_unlock", return_value={"ok": True, "woken": True, "typed_passcode": True}) as mock_unlock,
                patch.object(hid_client, "combo", return_value={"ok": True}) as mock_combo,
                app.test_client() as client,
            ):
                sess._latest_ts = 99.0
                r_st = client.get(f"/api/v1/agent/devices/{self.ios_udid}/status")
                self.assertEqual(r_st.status_code, 200)
                self.assertEqual(r_st.get_json()["data"]["hid"]["active_channel"], "hid")

                r_shot = client.get(f"/api/v1/agent/devices/{self.ios_udid}/screenshot?source=stream")
                self.assertEqual(r_shot.status_code, 200)
                self.assertEqual(r_shot.headers.get("X-Screenshot-Source"), "stream")
                self.assertEqual(r_shot.data, fake_jpeg)
                self.assertNotIn(self.ios_udid, self.fake.connect_calls)

                # HID tap skips WDA connect when HID is active
                r_tap = client.post(f"/api/v1/agent/devices/{self.ios_udid}/tap", json={"nx": 0.4, "ny": 0.6})
                self.assertEqual(r_tap.status_code, 200)
                self.assertEqual(r_tap.get_json()["data"]["via"], "hid")
                self.assertNotIn(self.ios_udid, self.fake.connect_calls)
                mock_tap.assert_called_once_with(0.4, 0.6)

                r_mode = client.post(f"/api/v1/agent/devices/{self.ios_udid}/hid/mode", json={"mode": "wda"})
                self.assertEqual(r_mode.status_code, 200)
                self.assertEqual(r_mode.get_json()["data"]["mode"], "wda")

                r_unlock = client.post(f"/api/v1/agent/devices/{self.ios_udid}/hid/unlock", json={"passcode": "000000"})
                self.assertEqual(r_unlock.status_code, 200)
                mock_unlock.assert_called_once_with("000000")

                r_combo = client.post(f"/api/v1/agent/devices/{self.ios_udid}/hid/combo", json={"modifiers": ["cmd", "shift"], "key": "n"})
                self.assertEqual(r_combo.status_code, 200)
                mock_combo.assert_called_once_with(["cmd", "shift"], "n", hold_ms=40)
        finally:
            esp32_hid_registry.configure({})
            state.streams.clear()
            state.streams.update(prev_streams)

    def test_image_helpers_resize_crop_grid_and_multimetric_diff(self):
        import io
        from PIL import Image, ImageDraw
        from utils.image_utils import image_diff_metrics, parse_norm_rect, process_agent_image

        def _make_img(size=(1200, 2400), color=(30, 30, 40), patch=None):
            img = Image.new("RGB", size, color)
            if patch is not None:
                box, pcolor = patch
                ImageDraw.Draw(img).rectangle(box, fill=pcolor)
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=90)
            return buf.getvalue()

        raw = _make_img()
        out_bytes, out_sz, orig_sz = process_agent_image(raw, max_dim=900, grid=True, quality=80)
        self.assertEqual(orig_sz, (1200, 2400))
        self.assertEqual(max(out_sz), 900)
        self.assertEqual(out_bytes[:2], b"\xff\xd8")

        crop_rect = parse_norm_rect("0.5,0.5,0.5,0.5")
        c_bytes, c_sz, c_orig = process_agent_image(raw, max_dim=600, crop=crop_rect, grid=True, quality=80)
        self.assertEqual(c_orig, (1200, 2400))
        self.assertEqual(c_sz, (300, 600))
        self.assertEqual(c_bytes[:2], b"\xff\xd8")

        # Status-bar-only flicker (top 4%) must be ignored by default
        img_a = _make_img(size=(400, 800))
        img_status = _make_img(size=(400, 800), patch=((0, 0, 400, 28), (255, 255, 255)))
        m_status = image_diff_metrics(img_a, img_status)
        self.assertFalse(m_status["changed"])

        # Small colored button change near tap_xy (0.5, 0.5) must be caught
        img_btn = _make_img(size=(400, 800), patch=((175, 375, 225, 425), (255, 60, 60)))
        m_btn = image_diff_metrics(img_a, img_btn, tap_xy=(0.5, 0.5))
        self.assertTrue(m_btn["changed"])
        self.assertGreater(m_btn["local_changed_pct"], 5.0)

        # Region outside change reports unchanged
        m_other = image_diff_metrics(img_a, img_btn, region=(0.0, 0.1, 0.25, 0.2))
        self.assertFalse(m_other["changed"])

    def test_cached_devices_compressed_shot_tap_check_batch_status_and_auto_reservation(self):
        import io
        from datetime import datetime, timedelta
        from PIL import Image, ImageDraw
        from services.idle_reaper import IdleReaper

        def _make_jpeg(fill=(20, 20, 30), patch=None):
            img = Image.new("RGB", (600, 1200), fill)
            if patch is not None:
                ImageDraw.Draw(img).rectangle(patch[0], fill=patch[1])
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=85)
            return buf.getvalue()

        frame1 = _make_jpeg()
        frame2 = _make_jpeg(patch=((200, 400, 400, 800), (240, 80, 60)))
        self.c_ios.screenshot.side_effect = [frame1, frame2, frame2, frame2]

        app = Flask(__name__)
        app.register_blueprint(agent_bp)
        token_user = {"id": 0, "username": "agent-api", "role": "admin", "is_active": 1}

        fake_discover = MagicMock(return_value=list(state.devices.values()))
        self.fake.discover = fake_discover

        fake_res_store = {}

        def _fake_get(did):
            return fake_res_store.get(did)

        def _fake_claim(did, user, minutes=60):
            rec = {
                "device_id": did,
                "user_id": user["id"],
                "username": user["username"],
                "created_at": datetime.now().isoformat(sep=" "),
                "expires_at": (datetime.now() + timedelta(minutes=minutes)).isoformat(sep=" "),
            }
            fake_res_store[did] = rec
            return rec

        with (
            patch("services.auth_service.current_user", return_value=token_user),
            patch("api.agent_api.get_adapter", return_value=self.fake),
            patch("services.ios_control_service.get_adapter", return_value=self.fake),
            patch("api.agent_api._resolve_claim_user", return_value={**token_user, "id": 1}),
            patch("api.agent_api.reservations.get", side_effect=_fake_get),
            patch("api.agent_api.reservations.claim", side_effect=_fake_claim),
            patch("api.agent_api.time.sleep", return_value=None),
            patch("services.ios_control_service.ios_control_service.hid_status", return_value={"configured": False, "active_channel": "wda"}),
            app.test_client() as client,
        ):
            # 1. Cached /devices skips discover(); ?rescan=1 calls discover()
            r_cached = client.get("/api/v1/agent/devices")
            self.assertEqual(r_cached.status_code, 200)
            self.assertTrue(r_cached.get_json()["data"]["cached"])
            fake_discover.assert_not_called()

            r_rescan = client.get("/api/v1/agent/devices?rescan=1")
            self.assertEqual(r_rescan.status_code, 200)
            self.assertFalse(r_rescan.get_json()["data"]["cached"])
            fake_discover.assert_called_once()

            # 2. Compressed + cropped + gridded screenshot
            self.c_ios.screenshot.side_effect = None
            self.c_ios.screenshot.return_value = frame1
            r_shot = client.get(f"/api/v1/agent/devices/{self.ios_udid}/screenshot?max_dim=500&crop=0.2,0.2,0.6,0.6&grid=1")
            self.assertEqual(r_shot.status_code, 200)
            self.assertEqual(r_shot.headers.get("X-Original-Width"), "600")
            self.assertEqual(r_shot.headers.get("X-Image-Height"), "500")
            self.assertEqual(r_shot.headers.get("X-Image-Bytes"), str(len(r_shot.data)))
            # Auto-claimed reservation for id==0 synthetic token user
            self.assertIn(self.ios_udid, fake_res_store)
            self.assertEqual(fake_res_store[self.ios_udid]["user_id"], 1)
            self.assertEqual(fake_res_store[self.ios_udid]["username"], "agent-api")

            # 3. Auto-extend when remaining TTL < 30 min
            fake_res_store[self.ios_udid]["expires_at"] = (datetime.now() + timedelta(minutes=10)).isoformat(sep=" ")
            r_st = client.get(f"/api/v1/agent/devices/{self.ios_udid}/status")
            self.assertEqual(r_st.status_code, 200)
            st_data = r_st.get_json()["data"]
            self.assertTrue(st_data["reserved"])
            self.assertIn("占用中(agent-api)", st_data["summary"])
            self.assertGreater(st_data["reservation"]["remaining_sec"], 3000)

            # 4. Atomic tap_check returns changed + metrics + compressed image
            self.c_ios.screenshot.side_effect = [frame1, frame2]
            r_tc = client.post(
                f"/api/v1/agent/devices/{self.ios_udid}/tap_check",
                json={"nx": 0.5, "ny": 0.5, "wait": 0.1, "max_dim": 400, "grid": True},
            )
            self.assertEqual(r_tc.status_code, 200, r_tc.get_json())
            tc_data = r_tc.get_json()["data"]
            self.assertEqual(tc_data["status"], "ok")
            self.assertEqual(tc_data["consecutive_unchanged"], 0)
            self.assertTrue(tc_data["changed"])
            self.assertGreater(tc_data["changed_pct"], 5.0)
            self.assertGreater(tc_data["local_changed_pct"], 10.0)
            self.assertIn("data:image/jpeg;base64,", tc_data["image"])
            self.assertEqual(max(tc_data["image_size"]), 400)

            # 5. Batch executes multi-step sequence and returns compressed final_image
            self.c_ios.screenshot.side_effect = None
            self.c_ios.screenshot.return_value = frame2
            r_b = client.post(
                f"/api/v1/agent/devices/{self.ios_udid}/batch",
                json={
                    "steps": [
                        {"action": "tap", "nx": 0.5, "ny": 0.5},
                        {"action": "sleep", "seconds": 0.05},
                        {"action": "key", "name": "home"},
                    ],
                    "max_dim": 400,
                    "step_delay": 0,
                },
            )
            self.assertEqual(r_b.status_code, 200, r_b.get_json())
            b_data = r_b.get_json()["data"]
            self.assertTrue(b_data["ok"])
            self.assertEqual(b_data["executed"], 3)
            self.assertIn("data:image/jpeg;base64,", b_data["final_image"])

        # 6. IdleReaper skips actively reserved devices up to 1800s, releases unreserved ones
        reaper = IdleReaper(timeout_s=120)
        adapter = MagicMock()
        with (
            patch("services.runtime_state.state.viewer_count", return_value=0),
            patch("services.runtime_state.state.idle_seconds", return_value=300),
            patch("services.reservation_service.get", side_effect=lambda did: {"user_id": 1} if did == self.ios_udid else None),
        ):
            state.devices[self.and_udid].connected = True
            state.devices[self.ios_udid].connected = True
            reaper._tick(adapter)
            adapter.disconnect.assert_called_once_with(self.and_udid)

    def test_round2_ocr_find_dense_grid_list_summary_conditional_batch_and_paste_receipt(self):
        import io
        import sys
        from PIL import Image, ImageDraw
        from services import ocr_service
        from utils.image_utils import process_agent_image

        def _make_jpeg(size=(600, 1200), fill=(24, 24, 32), patch=None):
            img = Image.new("RGB", size, fill)
            if patch is not None:
                ImageDraw.Draw(img).rectangle(patch[0], fill=patch[1])
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=88)
            return buf.getvalue()

        # 1. Dense grid_step=0.05 renders cleanly
        raw_grid = _make_jpeg()
        g_bytes, g_sz, g_orig = process_agent_image(raw_grid, max_dim=900, grid=True, grid_step=0.05, quality=82)
        self.assertEqual(g_orig, (600, 1200))
        self.assertEqual(max(g_sz), 900)
        self.assertEqual(g_bytes[:2], b"\xff\xd8")

        # 2. Real Apple Vision OCR smoke test on macOS (if helper binary is built)
        if sys.platform == "darwin" and ocr_service._BIN_PATH.exists():
            from PIL import ImageFont

            canvas = Image.new("RGB", (800, 400), (255, 255, 255))
            draw = ImageDraw.Draw(canvas)
            try:
                font = ImageFont.truetype("/System/Library/Fonts/Supplemental/Arial Bold.ttf", 48)
            except Exception:
                font = ImageFont.load_default()
            draw.text((120, 160), "HELLO WORLD", fill=(0, 0, 0), font=font)
            buf = io.BytesIO()
            canvas.save(buf, format="JPEG", quality=92)
            ocr_res = ocr_service.run_ocr(buf.getvalue(), level="accurate")
            self.assertGreaterEqual(ocr_res["count"], 1)
            found = ocr_service.find_text(buf.getvalue(), "HELLO", region=(0.0, 0.2, 0.8, 0.6))
            self.assertTrue(found["found"])
            self.assertGreater(found["best"]["cx"], 0.1)
            self.assertLess(found["best"]["cx"], 0.8)

        # 3. API integration tests for enriched /devices, /ocr, /find --tap, conditional /batch, and paste receipt
        app = Flask(__name__)
        app.register_blueprint(agent_bp)
        token_user = {"id": 0, "username": "agent-api", "role": "admin", "is_active": 1}
        frame_a = _make_jpeg()
        frame_b = _make_jpeg(patch=((150, 300, 450, 900), (255, 100, 40)))

        mock_ocr_result = {
            "items": [
                {"text": "获取验证码", "confidence": 0.99, "x": 0.3, "y": 0.5, "w": 0.3, "h": 0.05, "cx": 0.45, "cy": 0.525},
                {"text": "¥19.9", "confidence": 0.98, "x": 0.1, "y": 0.8, "w": 0.15, "h": 0.04, "cx": 0.175, "cy": 0.82},
            ],
            "full_text": "获取验证码\n¥19.9",
            "count": 2,
            "engine": "apple_vision",
            "level": "accurate",
            "elapsed_ms": 120,
        }
        mock_find_hit = {
            "found": True, "query": "获取验证码", "count": 1,
            "best": mock_ocr_result["items"][0],
            "matches": [mock_ocr_result["items"][0]],
            "engine": "apple_vision", "level": "accurate", "elapsed_ms": 120,
        }
        mock_find_miss = {
            "found": False, "query": "不存在", "count": 0,
            "best": None, "matches": [],
            "engine": "apple_vision", "level": "accurate", "elapsed_ms": 110,
        }

        with (
            patch("services.auth_service.current_user", return_value=token_user),
            patch("api.agent_api.get_adapter", return_value=self.fake),
            patch("services.ios_control_service.get_adapter", return_value=self.fake),
            patch("api.agent_api._resolve_claim_user", return_value={**token_user, "id": 1}),
            patch("api.agent_api.reservations.get", return_value={"device_id": self.ios_udid, "user_id": 1, "username": "agent-api", "expires_at": "2099-01-01 00:00:00"}),
            patch("api.agent_api.reservations.claim", return_value=None),
            patch("api.agent_api.time.sleep", return_value=None),
            patch("api.agent_api.ocr_service.run_ocr", return_value=mock_ocr_result),
            patch("services.ios_control_service.ios_control_service.hid_status", return_value={"configured": False, "active_channel": "wda"}),
            app.test_client() as client,
        ):
            # Enriched GET /devices includes summary & ready
            r_devs = client.get("/api/v1/agent/devices")
            self.assertEqual(r_devs.status_code, 200)
            devs = r_devs.get_json()["data"]["devices"]
            self.assertIn("summary", devs[0])
            self.assertIn("ready", devs[0])
            self.assertIn("reserved", devs[0])

            # GET /ocr
            self.c_ios.screenshot.side_effect = None
            self.c_ios.screenshot.return_value = frame_a
            r_ocr = client.get(f"/api/v1/agent/devices/{self.ios_udid}/ocr")
            self.assertEqual(r_ocr.status_code, 200)
            self.assertEqual(r_ocr.get_json()["data"]["count"], 2)
            self.assertIn("¥19.9", r_ocr.get_json()["data"]["full_text"])

            # POST /find with tap=True
            self.c_ios.screenshot.side_effect = [frame_a, frame_b]
            with patch("api.agent_api.ocr_service.find_text", return_value=mock_find_hit):
                r_find = client.post(
                    f"/api/v1/agent/devices/{self.ios_udid}/find",
                    json={"query": "获取验证码", "tap": True, "max_dim": 400, "grid": True, "grid_step": 0.05},
                )
            self.assertEqual(r_find.status_code, 200, r_find.get_json())
            fd = r_find.get_json()["data"]
            self.assertTrue(fd["found"])
            self.assertTrue(fd["tapped"])
            self.assertTrue(fd["tap_check"]["changed"])
            self.assertIn("data:image/jpeg;base64,", fd["image"])
            self.assertEqual(fd["tap_check"]["grid_step"], 0.05)

            # Conditional batch: optional tap_text skip -> wait_text pass -> tap -> wait_changed pass
            import itertools

            tapped_flag = {"done": False}

            def _tap_side_effect(*_args, **_kwargs):
                tapped_flag["done"] = True

            self.c_ios.tap.side_effect = _tap_side_effect
            self.c_ios.screenshot.side_effect = lambda: frame_b if tapped_flag["done"] else frame_a
            try:
                with (
                    patch("api.agent_api.ocr_service.find_text", side_effect=lambda _img, q, **_kw: mock_find_hit if q == "获取验证码" else mock_find_miss),
                    patch("api.agent_api.time.monotonic", side_effect=itertools.count(0.0, 0.5)),
                ):
                    r_cb = client.post(
                        f"/api/v1/agent/devices/{self.ios_udid}/batch",
                        json={
                            "steps": [
                                {"action": "tap_text", "text": "不存在", "optional": True, "timeout": 0.2},
                                {"action": "wait_text", "text": "获取验证码", "timeout": 0.5},
                                {"action": "tap", "nx": 0.45, "ny": 0.525},
                                {"action": "wait_changed", "timeout": 0.5},
                            ],
                            "max_dim": 400,
                        },
                    )
            finally:
                self.c_ios.tap.side_effect = None
            self.assertEqual(r_cb.status_code, 200, r_cb.get_json())
            cb = r_cb.get_json()["data"]
            self.assertTrue(cb["ok"], cb)
            self.assertTrue(cb["results"][0]["result"]["skipped"])
            self.assertTrue(cb["results"][1]["result"]["found"])
            self.assertTrue(cb["results"][3]["result"]["changed"])

            # Conditional batch failure reports failed_step & stopped_at
            self.c_ios.screenshot.side_effect = None
            self.c_ios.screenshot.return_value = frame_a
            with (
                patch("api.agent_api.ocr_service.find_text", side_effect=lambda _img, q, **_kw: mock_find_hit if q == "获取验证码" else mock_find_miss),
                patch("api.agent_api.time.monotonic", side_effect=itertools.count(0.0, 0.5)),
            ):
                r_fail = client.post(
                    f"/api/v1/agent/devices/{self.ios_udid}/batch",
                    json={
                        "steps": [
                            {"action": "wait_text", "text": "获取验证码", "timeout": 0.2},
                            {"action": "wait_text", "text": "不存在", "timeout": 0.2},
                            {"action": "tap", "nx": 0.5, "ny": 0.5},
                        ],
                        "max_dim": 300,
                    },
                )
            self.assertEqual(r_fail.status_code, 200)
            fb = r_fail.get_json()["data"]
            self.assertFalse(fb["ok"])
            self.assertEqual(fb["failed_step"], 1)
            self.assertEqual(fb["stopped_at"], 1)
            self.assertEqual(fb["executed"], 2)
            self.assertIn("data:image/jpeg;base64,", fb["final_image"])

            # POST /text method="paste" retries once when first paste shows unchanged, then verifies
            self.c_ios.screenshot.side_effect = [frame_a, frame_a, frame_b]
            with (
                patch("api.agent_api.ios_control_service.input_text", return_value={"length": 2, "via": "hid_host_paste"}),
                patch("api.agent_api.ios_control_service.key", return_value={"key": "paste", "via": "hid"}) as mock_key,
                patch("api.agent_api.ocr_service.find_text", return_value=mock_find_hit),
            ):
                r_paste = client.post(
                    f"/api/v1/agent/devices/{self.ios_udid}/text",
                    json={"text": "获取验证码", "method": "paste", "verify_wait": 0.1},
                )
            self.assertEqual(r_paste.status_code, 200, r_paste.get_json())
            pd = r_paste.get_json()["data"]
            self.assertTrue(pd["paste_verified"])
            self.assertEqual(pd["paste_attempts"], 2)
            self.assertTrue(pd["ocr_matched"])
            mock_key.assert_called_once_with(self.ios_udid, "paste")
