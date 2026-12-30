"""Acceptance tests for TASK-3 round-3 fixes.

Covers:
  1. Zero-WDA ``back`` routed to the HID left-edge swipe gesture (no more 500),
     and unsupported keys/buttons surfacing as HTTP 400 instead of 500.
  2. ``find`` home-screen icon-label auto tap offset (-0.055), no false positive
     on in-app buttons, explicit offsets and ``auto_icon_offset=False``.
  3. ``type --paste`` anti-false-positive: unchanged frames / ``sent == 0`` must
     never return ``ok: True``; ``_paste_via_hid`` clipboard transparency.
  4. ``batch`` ``step_images`` modes and per-step ``step_delay`` overrides.
"""

from __future__ import annotations

import io
import unittest
from unittest.mock import MagicMock, patch

from flask import Flask
from PIL import Image, ImageDraw

from api.agent_api import bp as agent_bp
from ios.esp32_hid import ESP32HidClient, esp32_hid_registry
from services.device_models import MobileDevice
from services.ios_control_service import IOSControlService, ios_control_service
from services.runtime_state import state
from services.screen_guard import screen_guard
from utils.app_errors import AppError, ErrorCode

UDID = "IOS-ZERO-WDA-1"
WDA_UDID = "IOS-WDA-1"


def _make_jpeg(size=(600, 1200), fill=(24, 24, 32), patch=None):
    img = Image.new("RGB", size, fill)
    if patch is not None:
        ImageDraw.Draw(img).rectangle(patch[0], fill=patch[1])
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=88)
    return buf.getvalue()


def _item(text, *, cx, cy, w=0.15, h=0.02):
    return {
        "text": text,
        "confidence": 0.98,
        "x": round(max(0.0, cx - w / 2.0), 4),
        "y": round(max(0.0, cy - h / 2.0), 4),
        "w": w,
        "h": h,
        "cx": cx,
        "cy": cy,
    }


class TestRound3Fixes(unittest.TestCase):
    def setUp(self):
        self._prev_devices = dict(state.devices)
        self._prev_guard_ocr = screen_guard.get_ocr_fn()
        screen_guard.set_ocr_fn(lambda _b, **_kw: {"items": [], "full_text": "", "count": 0})
        state.devices.clear()
        state.devices[UDID] = MobileDevice(
            udid=UDID, platform="ios", source="ios",
            name="iPhone ZeroWDA", screen_width=390, screen_height=844,
            connected=True, local_wda_port=None,
        )
        state.devices[WDA_UDID] = MobileDevice(
            udid=WDA_UDID, platform="ios", source="ios",
            name="iPhone WDA", screen_width=390, screen_height=844,
            connected=True, local_wda_port=8100,
        )
        esp32_hid_registry.configure({"IOS_ESP32_HID_MAP": f'{{"{UDID}":"http://192.0.2.10"}}'})
        self.hid_client = esp32_hid_registry.get_client(UDID)
        assert self.hid_client is not None

        self.app = Flask(__name__)
        self.app.register_blueprint(agent_bp)
        self.token_user = {"id": 0, "username": "agent-api", "role": "admin", "is_active": 1}
        def _fake_res_get(did):
            return {
                "device_id": did, "user_id": 1, "username": "agent-api",
                "expires_at": "2099-01-01 00:00:00",
            }

        self._patches = [
            patch("services.auth_service.current_user", return_value=self.token_user),
            patch("api.agent_api.reservations.get", side_effect=_fake_res_get),
            patch("api.agent_api.reservations.claim", return_value=None),
            patch.object(self.hid_client, "health", return_value={
                "ok": True, "ble_connected": True, "ble_encrypted": True,
                "ble_name": "UMH-TEST", "fw_version": "2.1", "rssi": -22,
            }),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in reversed(self._patches):
            p.stop()
        esp32_hid_registry.configure({})
        screen_guard.set_ocr_fn(self._prev_guard_ocr)
        state.devices.clear()
        state.devices.update(self._prev_devices)

    # ── 1. back via HID edge swipe, no more 500 ──────────────────────────────
    def test_zero_wda_back_uses_hid_edge_swipe_and_unsupported_key_is_400(self):
        svc = IOSControlService()
        with patch.object(self.hid_client, "swipe", return_value={"ok": True}) as mock_swipe:
            res = svc.key(UDID, "back", skip_sync=True)
            self.assertEqual(res, {"ok": True, "method": "hid_edge_swipe", "key": "back"})
            mock_swipe.assert_called_once()
            args, kwargs = mock_swipe.call_args
            self.assertEqual((round(args[0], 3), round(args[1], 3)), (0.02, 0.5))
            self.assertEqual((round(args[2], 3), round(args[3], 3)), (0.78, 0.5))
            self.assertEqual(kwargs.get("duration_ms"), 250)

            res_btn = svc.button(UDID, "back", skip_sync=True)
            self.assertEqual(res_btn["method"], "hid_edge_swipe")
            self.assertEqual(res_btn["key"], "back")

        # Keys/buttons the HID channel cannot express must raise BAD_REQUEST (400),
        # never the misleading INTERNAL_ERROR 500. The board stays online and
        # BLE-connected; a transient send failure (auto mode) falls back into the
        # guard branch, which must classify the unmapped op as a client error.
        for fn, name, patch_target in (
            (svc.key, "enter", "key"),
            (svc.button, "rotate", "key"),
        ):
            with patch.object(
                self.hid_client, patch_target,
                side_effect=AppError(ErrorCode.INTERNAL_ERROR, "transient send failure"),
            ):
                with self.assertRaises(AppError) as ctx:
                    fn(UDID, name, skip_sync=True)
                self.assertEqual(ctx.exception.code, ErrorCode.BAD_REQUEST, f"{name}: {ctx.exception.message}")
                self.assertIn("Zero-WDA/HID 模式不支持操作", ctx.exception.message)

        # HTTP-level: /key back returns 200 with method=hid_edge_swipe
        frame = _make_jpeg()
        ctrl = MagicMock()
        ctrl.screenshot.return_value = frame
        fake_adapter = MagicMock()
        fake_adapter.controller.return_value = ctrl
        with (
            patch("api.agent_api.get_adapter", return_value=fake_adapter),
            patch.object(self.hid_client, "swipe", return_value={"ok": True}),
            self.app.test_client() as client,
        ):
            r = client.post(f"/api/v1/agent/devices/{UDID}/key", json={"name": "back"})
            self.assertEqual(r.status_code, 200, r.get_json())
            data = r.get_json()["data"]
            self.assertEqual(data.get("method"), "hid_edge_swipe")
            self.assertEqual(data.get("key"), "back")

            # Button the HID channel cannot express (rotate has no HID mapping)
            # -> HTTP 400 (not 500).
            r400 = client.post(f"/api/v1/agent/devices/{UDID}/key", json={"name": "rotate"})
            self.assertEqual(r400.status_code, 400, r400.get_json())
            self.assertIn("不支持操作", str(r400.get_json()))

    # ── 2. find icon-label auto offset ───────────────────────────────────────
    def _find_response(self, client, ocr_items, query, **extra):
        best = None
        for it in ocr_items:
            if it["text"] == query or query in it["text"]:
                best = it
                break
        find_res = {
            "found": best is not None,
            "query": query,
            "count": 1 if best else 0,
            "best": best,
            "matches": [best] if best else [],
            "engine": "apple_vision",
            "level": "accurate",
            "elapsed_ms": 50,
        }
        frame_a = _make_jpeg()
        frame_b = _make_jpeg(patch=((150, 300, 450, 900), (255, 100, 40)))
        ctrl = MagicMock()
        ctrl.screenshot.side_effect = [frame_a, frame_b, frame_b]
        fake_adapter = MagicMock()
        fake_adapter.controller.return_value = ctrl
        payload = {"query": query, "tap": True, "wait": 0.1, **extra}
        with (
            patch("api.agent_api.get_adapter", return_value=fake_adapter),
            patch("services.ios_control_service.get_adapter", return_value=fake_adapter),
            patch("api.agent_api.time.sleep", return_value=None),
            patch("api.agent_api.ocr_service.find_text", return_value=find_res),
            patch("api.agent_api.ocr_service.run_ocr", return_value={
                "items": ocr_items, "full_text": "", "count": len(ocr_items),
                "engine": "apple_vision", "level": "accurate", "elapsed_ms": 50,
            }),
        ):
            r = client.post(f"/api/v1/agent/devices/{WDA_UDID}/find", json=payload)
        self.assertEqual(r.status_code, 200, r.get_json())
        return r.get_json()["data"], ctrl

    def test_find_home_icon_grid_auto_shifts_tap_up(self):
        items = [
            _item("微信", cx=0.13, cy=0.30),
            _item("QQ", cx=0.38, cy=0.30),
            _item("设置", cx=0.63, cy=0.30),
            _item("相机", cx=0.88, cy=0.30),
        ]
        with self.app.test_client() as client:
            data, ctrl = self._find_response(client, items, "设置")
        self.assertTrue(data["found"])
        self.assertTrue(data["tap_adjusted"])
        self.assertEqual(data["original_point"], {"nx": 0.63, "ny": 0.30})
        self.assertAlmostEqual(data["tap_point"]["ny"], 0.30 - 0.055, places=3)
        self.assertAlmostEqual(data["tap_offset"]["dy"], -0.055, places=3)
        self.assertAlmostEqual(data["tap_offset"]["dx"], 0.0, places=3)
        # actual tap happened at the shifted point (390x844 -> x=246, y=207)
        ctrl.tap.assert_called()
        x, y = ctrl.tap.call_args.args[:2]
        self.assertAlmostEqual(y / 844.0, 0.30 - 0.055, places=2)

    def test_find_in_app_single_button_not_shifted(self):
        # One wide in-app button label, no icon grid peers -> no auto shift
        items = [
            _item("获取验证码", cx=0.45, cy=0.525, w=0.3, h=0.05),
            _item("¥19.9", cx=0.175, cy=0.82, w=0.15, h=0.04),
        ]
        with self.app.test_client() as client:
            data, ctrl = self._find_response(client, items, "获取验证码")
        self.assertFalse(data["tap_adjusted"])
        self.assertAlmostEqual(data["tap_point"]["ny"], 0.525, places=3)
        self.assertAlmostEqual(data["tap_offset"]["dy"], 0.0, places=3)

    def test_find_explicit_offset_and_auto_icon_offset_false(self):
        items = [
            _item("微信", cx=0.13, cy=0.30),
            _item("QQ", cx=0.38, cy=0.30),
            _item("设置", cx=0.63, cy=0.30),
            _item("相机", cx=0.88, cy=0.30),
        ]
        with self.app.test_client() as client:
            # Explicit offset_y wins over auto detection
            data, _ = self._find_response(client, items, "设置", offset_y=-0.1)
            self.assertTrue(data["tap_adjusted"])
            self.assertAlmostEqual(data["tap_point"]["ny"], 0.20, places=3)
            self.assertAlmostEqual(data["tap_offset"]["dy"], -0.1, places=3)

            # auto_icon_offset=False disables the heuristic entirely
            data2, _ = self._find_response(client, items, "设置", auto_icon_offset=False)
            self.assertFalse(data2["tap_adjusted"])
            self.assertAlmostEqual(data2["tap_point"]["ny"], 0.30, places=3)

    # ── 3. type/paste anti-false-positive ────────────────────────────────────
    def test_esp32_input_text_marks_partial_and_zero_sent(self):
        client = ESP32HidClient("http://192.0.2.10")
        resp_ok = MagicMock(status_code=200, content=b'{"ok":true,"sent":5}')
        resp_ok.json.return_value = {"ok": True, "sent": 5}
        resp_zero = MagicMock(status_code=200, content=b'{"ok":true,"sent":0}')
        resp_zero.json.return_value = {"ok": True, "sent": 0}
        resp_part = MagicMock(status_code=200, content=b'{"ok":true,"sent":2}')
        resp_part.json.return_value = {"ok": True, "sent": 2}
        with patch.object(client._session, "request", return_value=resp_ok):
            out = client.input_text("hello")
            self.assertEqual(out["sent"], 5)
            self.assertEqual(out["expected"], 5)
            self.assertFalse(out["partial"])
            self.assertNotEqual(out.get("ok"), False)
        with patch.object(client._session, "request", return_value=resp_zero):
            out0 = client.input_text("hello")
            self.assertEqual(out0["sent"], 0)
            self.assertTrue(out0["partial"])
            self.assertFalse(out0["ok"])
        with patch.object(client._session, "request", return_value=resp_part):
            outp = client.input_text("hello")
            self.assertTrue(outp["partial"])
            self.assertFalse(outp["ok"])

    def _post_text(self, client, payload):
        return client.post(f"/api/v1/agent/devices/{UDID}/text", json=payload)

    def test_paste_unverified_when_frames_unchanged_and_ok_when_changed(self):
        frame_a = _make_jpeg()
        frame_b = _make_jpeg(patch=((150, 300, 450, 900), (255, 100, 40)))
        fake_input = {
            "length": 4, "via": "hid_host_paste",
            "clipboard_method": "host_clipboard", "clipboard_error": None,
            "clipboard_verified": False,
        }
        with (
            patch("api.agent_api.time.sleep", return_value=None),
            patch("api.agent_api.ios_control_service.input_text", return_value=dict(fake_input)),
            patch("api.agent_api.ios_control_service.key", return_value={"key": "paste", "via": "hid"}),
            patch("api.agent_api.ios_control_service.screenshot") as mock_shot,
            self.app.test_client() as client,
        ):
            # Unchanged frames -> hard failure, no false positive
            mock_shot.return_value = {"bytes": frame_a, "source": "stream"}
            r_bad = self._post_text(client, {"text": "你好世界", "method": "paste", "verify_wait": 0.1})
            self.assertEqual(r_bad.status_code, 200)
            bad = r_bad.get_json()["data"]
            self.assertFalse(bad["ok"])
            self.assertFalse(bad["verified"])
            self.assertEqual(bad["status"], "paste_unverified")
            self.assertIn("diff_score", bad)
            self.assertEqual(bad["clipboard_method"], "host_clipboard")
            self.assertIn("字未进入输入框", bad["reason"])

            # Changed frames -> verified ok
            frames = iter([{"bytes": frame_a, "source": "stream"}, {"bytes": frame_b, "source": "stream"}])
            mock_shot.side_effect = lambda *a, **kw: next(frames)
            r_ok = self._post_text(client, {"text": "你好世界", "method": "paste", "verify_wait": 0.1})
            self.assertEqual(r_ok.status_code, 200)
            good = r_ok.get_json()["data"]
            self.assertTrue(good.get("verified"), good)
            self.assertNotEqual(good.get("ok"), False)
            self.assertNotEqual(good.get("status"), "paste_unverified")
            mock_shot.side_effect = None

    def test_sent_zero_never_returns_ok_true(self):
        frame_a = _make_jpeg()
        fake_input = {"length": 5, "via": "hid", "sent": 0, "expected": 5, "partial": True}
        with (
            patch("api.agent_api.time.sleep", return_value=None),
            patch("api.agent_api.ios_control_service.input_text", return_value=dict(fake_input)),
            patch("api.agent_api.ios_control_service.screenshot", return_value={"bytes": frame_a, "source": "stream"}),
            self.app.test_client() as client,
        ):
            r = self._post_text(client, {"text": "hello", "method": "keystroke", "verify": True, "verify_wait": 0.1})
            data = r.get_json()["data"]
            self.assertFalse(data["ok"])
            self.assertFalse(data["verified"])
            self.assertEqual(data["status"], "type_failed")
            self.assertIn("发送字符数为 0", data["reason"])

    def test_paste_via_hid_reports_clipboard_details_and_error(self):
        svc = IOSControlService()
        fake_ctrl = MagicMock()
        # WDA path: success -> clipboard_verified True
        state.devices[UDID].local_wda_port = 18100
        try:
            with (
                patch("services.ios_control_service.get_adapter") as mock_adapter,
                patch.object(self.hid_client, "key", return_value={"ok": True}),
            ):
                mock_adapter.return_value.controller.return_value = fake_ctrl
                res = svc._paste_via_hid(UDID, "测试", skip_sync=True)
                self.assertEqual(res["via"], "hid_wda_paste")
                self.assertEqual(res["clipboard_method"], "wda_pasteboard")
                self.assertTrue(res["clipboard_verified"])
                self.assertIsNone(res["clipboard_error"])

            # WDA raises -> error is surfaced, host clipboard path unverified
            fake_ctrl.set_pasteboard.side_effect = RuntimeError("wda exploded")
            with (
                patch("services.ios_control_service.get_adapter") as mock_adapter,
                patch("services.ios_control_service.set_host_clipboard", return_value=True),
                patch("services.ios_control_service.time.sleep"),
                patch.object(self.hid_client, "key", return_value={"ok": True}),
            ):
                mock_adapter.return_value.controller.return_value = fake_ctrl
                res2 = svc._paste_via_hid(UDID, "测试", skip_sync=True)
                self.assertEqual(res2["via"], "hid_host_paste")
                self.assertEqual(res2["clipboard_method"], "host_clipboard")
                self.assertFalse(res2["clipboard_verified"])
                self.assertIn("wda exploded", res2["clipboard_error"])
        finally:
            state.devices[UDID].local_wda_port = None
            fake_ctrl.set_pasteboard.side_effect = None

    def test_non_paste_type_without_verify_stays_compatible(self):
        frame_a = _make_jpeg()
        with (
            patch("api.agent_api.ios_control_service.input_text", return_value={"length": 2, "via": "wda"}),
            patch("api.agent_api.ios_control_service.screenshot", return_value={"bytes": frame_a, "source": "stream"}),
            self.app.test_client() as client,
        ):
            r = self._post_text(client, {"text": "hi", "method": "keystroke"})
            data = r.get_json()["data"]
            self.assertNotIn("verified", data)
            self.assertNotEqual(data.get("ok"), False)

    # ── 4. batch step_images & per-step overrides ────────────────────────────
    def _run_batch(self, client, payload, frame=None):
        frame = frame or _make_jpeg()
        ctrl = MagicMock()
        ctrl.screenshot.return_value = frame
        ctrl.get_window_size.return_value = (390, 844)
        fake_adapter = MagicMock()
        fake_adapter.controller.return_value = ctrl
        with (
            patch("api.agent_api.get_adapter", return_value=fake_adapter),
            patch("services.ios_control_service.get_adapter", return_value=fake_adapter),
        ):
            return client.post(f"/api/v1/agent/devices/{WDA_UDID}/batch", json=payload), ctrl

    def test_batch_step_images_none_failed_all(self):
        steps = [{"action": "tap", "nx": 0.5, "ny": 0.5}, {"action": "sleep", "seconds": 0.01}]
        with self.app.test_client() as client:
            # default none -> no per-step images
            r, _ = self._run_batch(client, {"steps": steps, "step_delay": 0})
            data = r.get_json()["data"]
            self.assertTrue(data["ok"], data)
            for entry in data["results"]:
                self.assertNotIn("image", entry)
            self.assertIn("final_image", data)

            # all -> every step carries an image
            r_all, _ = self._run_batch(client, {"steps": steps, "step_delay": 0, "step_images": "all"})
            data_all = r_all.get_json()["data"]
            self.assertTrue(data_all["ok"], data_all)
            for entry in data_all["results"]:
                self.assertIn("data:image/jpeg;base64,", entry.get("image", ""))

            # failed -> successful steps carry no image
            r_f, _ = self._run_batch(client, {"steps": steps, "step_delay": 0, "step_images": "failed"})
            data_f = r_f.get_json()["data"]
            for entry in data_f["results"]:
                self.assertNotIn("image", entry)

            # failed -> the failing step carries an image
            fail_steps = [{"action": "key"}, {"action": "tap", "nx": 0.5, "ny": 0.5}]
            r_ff, _ = self._run_batch(
                client,
                {"steps": fail_steps, "step_delay": 0, "step_images": "failed", "stop_on_error": False},
            )
            data_ff = r_ff.get_json()["data"]
            self.assertFalse(data_ff["ok"])
            failed_entries = [e for e in data_ff["results"] if not e["ok"]]
            ok_entries = [e for e in data_ff["results"] if e["ok"]]
            self.assertTrue(failed_entries)
            self.assertIn("data:image/jpeg;base64,", failed_entries[0].get("image", ""))
            for entry in ok_entries:
                self.assertNotIn("image", entry)

    def test_batch_per_step_delay_override(self):
        steps = [
            {"action": "tap", "nx": 0.5, "ny": 0.5},
            {"action": "tap", "nx": 0.4, "ny": 0.4, "step_delay": 0},
            {"action": "sleep", "seconds": 0.01},
        ]
        with (
            patch("api.agent_api.time.sleep") as mock_sleep,
            self.app.test_client() as client,
        ):
            r, _ = self._run_batch(client, {"steps": steps, "step_delay": 0.2})
            data = r.get_json()["data"]
            self.assertTrue(data["ok"], data)
            delay_calls = [c.args[0] for c in mock_sleep.call_args_list if c.args]
            # Exactly one batch-level 0.2s delay (after step 0); the per-step
            # step_delay=0 override suppresses the delay after step 1.
            self.assertEqual(delay_calls.count(0.2), 1, delay_calls)
